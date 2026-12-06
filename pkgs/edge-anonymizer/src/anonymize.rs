use std::time::Instant;

use anyhow::Result;
use serde::Serialize;
use zeroize::{Zeroize, ZeroizeOnDrop, Zeroizing};

pub const MODEL_SIZE: u32 = 640;
pub const NUM_ANCHORS: usize = 8400;
pub const NUM_MASK_PROTOS: usize = 32;
pub const PROTO_SIZE: usize = 160;
pub const NUM_COCO_CLASSES: usize = 80;
pub const NUM_KEYPOINTS: usize = 17;
pub const UPPER_BODY_KEYPOINTS: usize = 11;

pub const ANON_RGB: [u8; 3] = [128, 128, 128];
const LETTERBOX_PAD_VAL: f32 = 114.0 / 255.0;

pub const COCO_KEYPOINT_NAMES: [&str; NUM_KEYPOINTS] = [
    "nose",
    "left_eye",
    "right_eye",
    "left_ear",
    "right_ear",
    "left_shoulder",
    "right_shoulder",
    "left_elbow",
    "right_elbow",
    "left_wrist",
    "right_wrist",
    "left_hip",
    "right_hip",
    "left_knee",
    "right_knee",
    "left_ankle",
    "right_ankle",
];

const COCO_SKELETON_EDGES: [(usize, usize); 19] = [
    (15, 13),
    (13, 11),
    (16, 14),
    (14, 12),
    (11, 12),
    (5, 11),
    (6, 12),
    (5, 6),
    (5, 7),
    (6, 8),
    (7, 9),
    (8, 10),
    (1, 2),
    (0, 1),
    (0, 2),
    (1, 3),
    (2, 4),
    (3, 5),
    (4, 6),
];

/// Raw RGB24 frame held exclusively in volatile RAM and wiped on drop.
#[derive(Zeroize, ZeroizeOnDrop)]
pub struct RawFrame {
    pub width: u32,
    pub height: u32,
    pub frame_id: u64,
    pub timestamp_ns: u64,
    pub data: Zeroizing<Vec<u8>>,
}

impl RawFrame {
    pub fn new(width: u32, height: u32, frame_id: u64, timestamp_ns: u64, data: Vec<u8>) -> Self {
        Self {
            width,
            height,
            frame_id,
            timestamp_ns,
            data: Zeroizing::new(data),
        }
    }
}

/// Letterboxed NCHW 1x3x640x640 f32 input tensor wiped on drop.
#[derive(Zeroize, ZeroizeOnDrop)]
pub struct InputTensor {
    pub model_width: u32,
    pub model_height: u32,
    pub src_width: u32,
    pub src_height: u32,
    pub scale: f32,
    pub pad_x: u32,
    pub pad_y: u32,
    pub data: Zeroizing<Vec<f32>>,
}

/// Anonymized RGB24 output frame ready for RTSP encoding or audit inspection.
#[derive(Debug, Clone)]
pub struct AnonymizedFrame {
    pub width: u32,
    pub height: u32,
    pub frame_id: u64,
    pub timestamp_ns: u64,
    pub data: Vec<u8>,
}

/// Output bundle and per-frame timing/masking metrics from `process_frame`.
#[derive(Debug, Clone)]
pub struct ProcessOutcome {
    pub anonymized: AnonymizedFrame,
    pub telemetry: TelemetryFrame,
    pub infer_ms: u64,
    pub total_ms: u64,
    pub masked_pixels: usize,
}

#[derive(Debug, Clone)]
pub struct AnonymizeConfig {
    pub mask_dilation_px: u32,
    pub max_inference_ms: u64,
    pub conf_threshold: f32,
    pub iou_threshold: f32,
    pub mask_threshold: f32,
}

impl Default for AnonymizeConfig {
    fn default() -> Self {
        Self {
            mask_dilation_px: 8,
            max_inference_ms: 33,
            conf_threshold: 0.35,
            iou_threshold: 0.45,
            mask_threshold: 0.50,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct BBox {
    pub x1: f32,
    pub y1: f32,
    pub x2: f32,
    pub y2: f32,
    pub confidence: f32,
}

#[derive(Debug, Clone)]
pub struct RawOutputs {
    /// YOLOv8n-seg detection head `[1, 116, 8400]` flattened row-major.
    pub seg_boxes: Vec<f32>,
    /// YOLOv8n-seg mask prototypes `[1, 32, 160, 160]` flattened row-major.
    pub seg_protos: Vec<f32>,
    /// YOLOv8n-pose detection head `[1, 56, 8400]` flattened row-major.
    pub pose_boxes: Vec<f32>,
}

#[derive(Debug, Clone)]
pub struct SegCandidate {
    pub bbox: BBox,
    pub coeffs: [f32; NUM_MASK_PROTOS],
}

#[derive(Debug, Clone)]
pub struct PoseDetection {
    pub bbox: BBox,
    /// `(x, y, conf)` in letterboxed `640x640` pixel coordinates.
    pub keypoints_model: [(f32, f32, f32); NUM_KEYPOINTS],
}

#[derive(Debug, Clone, Copy, Serialize, PartialEq)]
pub struct Keypoint {
    pub name: &'static str,
    pub x: f32,
    pub y: f32,
    pub confidence: f32,
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct SubjectTelemetry {
    pub subject_index: usize,
    pub upper_body: Vec<Keypoint>,
    pub full_body: Vec<Keypoint>,
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct TelemetryFrame {
    pub frame_id: u64,
    pub timestamp_ns: u64,
    pub subject_count: usize,
    pub subjects: Vec<SubjectTelemetry>,
}

/// Abstract inference engine implemented by CPU ORT, TensorRT shim, or mock backend.
pub trait InferenceBackend: Send {
    fn infer(&mut self, input: &InputTensor) -> Result<RawOutputs>;
}

/// Letterboxes RGB24 source frame into NCHW `[1, 3, 640, 640]` `[0.0, 1.0]` tensor.
pub fn letterbox_preprocess(frame: &RawFrame) -> InputTensor {
    let dst_w = MODEL_SIZE;
    let dst_h = MODEL_SIZE;
    let src_w = frame.width.max(1);
    let src_h = frame.height.max(1);

    let scale = (dst_w as f32 / src_w as f32).min(dst_h as f32 / src_h as f32);
    let new_w = ((src_w as f32 * scale).round() as u32).clamp(1, dst_w);
    let new_h = ((src_h as f32 * scale).round() as u32).clamp(1, dst_h);

    let pad_x = (dst_w - new_w) / 2;
    let pad_y = (dst_h - new_h) / 2;

    let plane_len = (dst_w * dst_h) as usize;
    let mut tensor = vec![LETTERBOX_PAD_VAL; 3 * plane_len];

    let src = frame.data.as_slice();
    let expected_src_len = (frame.width * frame.height * 3) as usize;
    if src.len() >= expected_src_len && frame.width > 0 && frame.height > 0 {
        for dy in 0..new_h {
            let sy = (((dy as f32 + 0.5) / scale) - 0.5)
                .round()
                .clamp(0.0, (src_h - 1) as f32) as usize;
            let out_y = (dy + pad_y) as usize;
            let out_row = out_y * dst_w as usize;
            let src_row = sy * src_w as usize;

            for dx in 0..new_w {
                let sx = (((dx as f32 + 0.5) / scale) - 0.5)
                    .round()
                    .clamp(0.0, (src_w - 1) as f32) as usize;
                let s_idx = (src_row + sx) * 3;
                let d_idx = out_row + (dx + pad_x) as usize;
                tensor[d_idx] = src[s_idx] as f32 * (1.0 / 255.0);
                tensor[plane_len + d_idx] = src[s_idx + 1] as f32 * (1.0 / 255.0);
                tensor[2 * plane_len + d_idx] = src[s_idx + 2] as f32 * (1.0 / 255.0);
            }
        }
    }

    InputTensor {
        model_width: dst_w,
        model_height: dst_h,
        src_width: frame.width,
        src_height: frame.height,
        scale,
        pad_x,
        pad_y,
        data: Zeroizing::new(tensor),
    }
}

pub fn box_iou(a: &BBox, b: &BBox) -> f32 {
    let ix1 = a.x1.max(b.x1);
    let iy1 = a.y1.max(b.y1);
    let ix2 = a.x2.min(b.x2);
    let iy2 = a.y2.min(b.y2);

    let iw = (ix2 - ix1).max(0.0);
    let ih = (iy2 - iy1).max(0.0);
    let inter = iw * ih;
    if inter <= 0.0 {
        return 0.0;
    }

    let area_a = (a.x2 - a.x1).max(0.0) * (a.y2 - a.y1).max(0.0);
    let area_b = (b.x2 - b.x1).max(0.0) * (b.y2 - b.y1).max(0.0);
    let union = area_a + area_b - inter;
    if union <= 0.0 {
        0.0
    } else {
        inter / union
    }
}

pub fn nms_by_bbox<T, F>(items: Vec<T>, iou_threshold: f32, bbox_fn: F) -> Vec<T>
where
    F: Fn(&T) -> &BBox,
{
    let mut indexed: Vec<(usize, T)> = items.into_iter().enumerate().collect();
    indexed.sort_by(|(_, a), (_, b)| {
        bbox_fn(b)
            .confidence
            .total_cmp(&bbox_fn(a).confidence)
    });

    let mut kept: Vec<T> = Vec::new();
    for (_, cand) in indexed {
        let cand_box = bbox_fn(&cand);
        let suppressed = kept
            .iter()
            .any(|k| box_iou(bbox_fn(k), cand_box) > iou_threshold);
        if !suppressed {
            kept.push(cand);
        }
    }
    kept
}

/// Decodes YOLOv8n-seg head (`[1, 116, 8400]`) for person class (`0`) and applies NMS.
pub fn decode_seg_candidates(
    seg_boxes: &[f32],
    conf_threshold: f32,
    iou_threshold: f32,
) -> Vec<SegCandidate> {
    let expected_len = (4 + NUM_COCO_CLASSES + NUM_MASK_PROTOS) * NUM_ANCHORS;
    if seg_boxes.len() < expected_len {
        return Vec::new();
    }

    let mut candidates = Vec::new();
    for a in 0..NUM_ANCHORS {
        let conf = seg_boxes[4 * NUM_ANCHORS + a];
        if conf < conf_threshold {
            continue;
        }
        let cx = seg_boxes[a];
        let cy = seg_boxes[NUM_ANCHORS + a];
        let w = seg_boxes[2 * NUM_ANCHORS + a];
        let h = seg_boxes[3 * NUM_ANCHORS + a];

        let mut coeffs = [0.0f32; NUM_MASK_PROTOS];
        for (c, slot) in coeffs.iter_mut().enumerate() {
            *slot = seg_boxes[(4 + NUM_COCO_CLASSES + c) * NUM_ANCHORS + a];
        }

        candidates.push(SegCandidate {
            bbox: BBox {
                x1: cx - w * 0.5,
                y1: cy - h * 0.5,
                x2: cx + w * 0.5,
                y2: cy + h * 0.5,
                confidence: conf,
            },
            coeffs,
        });
    }

    nms_by_bbox(candidates, iou_threshold, |c| &c.bbox)
}

/// Decodes YOLOv8n-pose head (`[1, 56, 8400]`) and applies NMS.
pub fn decode_pose_detections(
    pose_boxes: &[f32],
    conf_threshold: f32,
    iou_threshold: f32,
) -> Vec<PoseDetection> {
    let expected_len = (5 + NUM_KEYPOINTS * 3) * NUM_ANCHORS;
    if pose_boxes.len() < expected_len {
        return Vec::new();
    }

    let mut candidates = Vec::new();
    for a in 0..NUM_ANCHORS {
        let conf = pose_boxes[4 * NUM_ANCHORS + a];
        if conf < conf_threshold {
            continue;
        }
        let cx = pose_boxes[a];
        let cy = pose_boxes[NUM_ANCHORS + a];
        let w = pose_boxes[2 * NUM_ANCHORS + a];
        let h = pose_boxes[3 * NUM_ANCHORS + a];

        let mut keypoints_model = [(0.0f32, 0.0f32, 0.0f32); NUM_KEYPOINTS];
        for (k, slot) in keypoints_model.iter_mut().enumerate() {
            let base = (5 + k * 3) * NUM_ANCHORS + a;
            *slot = (
                pose_boxes[base],
                pose_boxes[base + NUM_ANCHORS],
                pose_boxes[base + 2 * NUM_ANCHORS],
            );
        }

        candidates.push(PoseDetection {
            bbox: BBox {
                x1: cx - w * 0.5,
                y1: cy - h * 0.5,
                x2: cx + w * 0.5,
                y2: cy + h * 0.5,
                confidence: conf,
            },
            keypoints_model,
        });
    }

    let mut kept = nms_by_bbox(candidates, iou_threshold, |p| &p.bbox);
    // Ephemeral left-to-right per-frame ordering (zero cross-frame identity).
    kept.sort_by(|a, b| a.bbox.x1.total_cmp(&b.bbox.x1));
    kept
}

#[inline]
fn sigmoid(x: f32) -> f32 {
    1.0 / (1.0 + (-x).exp())
}

#[inline]
fn model_to_source_x(mx: f32, pad_x: u32, scale: f32, src_w: u32) -> f32 {
    ((mx - pad_x as f32) / scale).clamp(0.0, src_w as f32)
}

#[inline]
fn model_to_source_y(my: f32, pad_y: u32, scale: f32, src_h: u32) -> f32 {
    ((my - pad_y as f32) / scale).clamp(0.0, src_h as f32)
}

/// Synthesizes full-resolution binary foreground mask (0 or 1) from seg candidates and protos.
pub fn synthesize_person_mask(
    candidates: &[SegCandidate],
    seg_protos: &[f32],
    tensor: &InputTensor,
    mask_threshold: f32,
) -> Vec<u8> {
    let w = tensor.src_width as usize;
    let h = tensor.src_height as usize;
    let mut mask = vec![0u8; w * h];

    let proto_plane = PROTO_SIZE * PROTO_SIZE;
    if seg_protos.len() < NUM_MASK_PROTOS * proto_plane || w == 0 || h == 0 {
        return mask;
    }

    let proto_scale = PROTO_SIZE as f32 / MODEL_SIZE as f32;
    let mut proto_roi = vec![0.0f32; proto_plane];

    for cand in candidates {
        let bx1 = model_to_source_x(cand.bbox.x1, tensor.pad_x, tensor.scale, tensor.src_width)
            .floor() as usize;
        let by1 = model_to_source_y(cand.bbox.y1, tensor.pad_y, tensor.scale, tensor.src_height)
            .floor() as usize;
        let bx2 = model_to_source_x(cand.bbox.x2, tensor.pad_x, tensor.scale, tensor.src_width)
            .ceil() as usize;
        let by2 = model_to_source_y(cand.bbox.y2, tensor.pad_y, tensor.scale, tensor.src_height)
            .ceil() as usize;

        let bx2 = bx2.min(w);
        let by2 = by2.min(h);
        if bx1 >= bx2 || by1 >= by2 {
            continue;
        }

        let px1 = ((cand.bbox.x1 * proto_scale).floor() as i32 - 1).clamp(0, (PROTO_SIZE - 1) as i32)
            as usize;
        let py1 = ((cand.bbox.y1 * proto_scale).floor() as i32 - 1).clamp(0, (PROTO_SIZE - 1) as i32)
            as usize;
        let px2 = ((cand.bbox.x2 * proto_scale).ceil() as i32 + 1).clamp(0, PROTO_SIZE as i32)
            as usize;
        let py2 = ((cand.bbox.y2 * proto_scale).ceil() as i32 + 1).clamp(0, PROTO_SIZE as i32)
            as usize;

        for py in py1..py2 {
            let row_off = py * PROTO_SIZE;
            for px in px1..px2 {
                let p_idx = row_off + px;
                let mut sum = 0.0f32;
                for (c, &coeff) in cand.coeffs.iter().enumerate() {
                    sum += coeff * seg_protos[c * proto_plane + p_idx];
                }
                proto_roi[p_idx] = sigmoid(sum);
            }
        }

        for sy in by1..by2 {
            let py_f = ((sy as f32 + 0.5) * tensor.scale + tensor.pad_y as f32) * proto_scale - 0.5;
            let py0 = py_f.floor().clamp(0.0, (PROTO_SIZE - 1) as f32) as usize;
            let py1_i = (py0 + 1).min(PROTO_SIZE - 1);
            let wy = (py_f - py0 as f32).clamp(0.0, 1.0);
            let row_m = sy * w;

            for sx in bx1..bx2 {
                let px_f =
                    ((sx as f32 + 0.5) * tensor.scale + tensor.pad_x as f32) * proto_scale - 0.5;
                let px0 = px_f.floor().clamp(0.0, (PROTO_SIZE - 1) as f32) as usize;
                let px1_i = (px0 + 1).min(PROTO_SIZE - 1);
                let wx = (px_f - px0 as f32).clamp(0.0, 1.0);

                let v00 = proto_roi[py0 * PROTO_SIZE + px0];
                let v10 = proto_roi[py0 * PROTO_SIZE + px1_i];
                let v01 = proto_roi[py1_i * PROTO_SIZE + px0];
                let v11 = proto_roi[py1_i * PROTO_SIZE + px1_i];

                let top = v00 + wx * (v10 - v00);
                let bot = v01 + wx * (v11 - v01);
                let prob = top + wy * (bot - top);

                if prob >= mask_threshold {
                    mask[row_m + sx] = 1;
                }
            }
        }
    }

    mask
}

/// O(W * H) separable square morphological dilation (`(2*radius+1) x (2*radius+1)`).
pub fn dilate_mask(mask: &[u8], width: u32, height: u32, radius: u32) -> Vec<u8> {
    let w = width as usize;
    let h = height as usize;
    if mask.len() < w * h || w == 0 || h == 0 || radius == 0 {
        return mask.to_vec();
    }

    let r = radius as usize;
    let mut horiz = vec![0u8; w * h];

    // Horizontal 1D dilation via sliding foreground count.
    for y in 0..h {
        let row = y * w;
        let mut count = 0usize;
        let init_end = r.min(w - 1);
        for x in 0..=init_end {
            if mask[row + x] != 0 {
                count += 1;
            }
        }
        for x in 0..w {
            if x > r && mask[row + x - r - 1] != 0 {
                count -= 1;
            }
            if x + r < w && x > 0 && mask[row + x + r] != 0 {
                count += 1;
            }
            if count > 0 {
                horiz[row + x] = 1;
            }
        }
    }

    // Vertical 1D dilation over `horiz`.
    let mut out = vec![0u8; w * h];
    for x in 0..w {
        let mut count = 0usize;
        let init_end = r.min(h - 1);
        for y in 0..=init_end {
            if horiz[y * w + x] != 0 {
                count += 1;
            }
        }
        for y in 0..h {
            if y > r && horiz[(y - r - 1) * w + x] != 0 {
                count -= 1;
            }
            if y + r < h && y > 0 && horiz[(y + r) * w + x] != 0 {
                count += 1;
            }
            if count > 0 {
                out[y * w + x] = 1;
            }
        }
    }

    out
}

/// Overwrites every foreground pixel in-place in volatile RAM with `(128, 128, 128)`.
pub fn apply_mask_inplace(frame: &mut RawFrame, dilated_mask: &[u8]) {
    let pixels = (frame.width * frame.height) as usize;
    let buf = frame.data.as_mut_slice();
    if buf.len() < pixels * 3 || dilated_mask.len() < pixels {
        return;
    }

    for (idx, &fg) in dilated_mask.iter().take(pixels).enumerate() {
        if fg != 0 {
            let base = idx * 3;
            buf[base] = ANON_RGB[0];
            buf[base + 1] = ANON_RGB[1];
            buf[base + 2] = ANON_RGB[2];
        }
    }
}

/// Extracts normalized `[0.0, 1.0]` COCO-17 keypoints with ephemeral `subject_index: 0..N`.
pub fn build_telemetry(
    frame_id: u64,
    timestamp_ns: u64,
    poses: &[PoseDetection],
    tensor: &InputTensor,
) -> TelemetryFrame {
    let w_f = tensor.src_width.max(1) as f32;
    let h_f = tensor.src_height.max(1) as f32;

    let subjects: Vec<SubjectTelemetry> = poses
        .iter()
        .enumerate()
        .map(|(subject_index, pose)| {
            let full_body: Vec<Keypoint> = pose
                .keypoints_model
                .iter()
                .enumerate()
                .map(|(k, &(mx, my, conf))| {
                    let sx = model_to_source_x(mx, tensor.pad_x, tensor.scale, tensor.src_width);
                    let sy = model_to_source_y(my, tensor.pad_y, tensor.scale, tensor.src_height);
                    Keypoint {
                        name: COCO_KEYPOINT_NAMES[k],
                        x: (sx / w_f).clamp(0.0, 1.0),
                        y: (sy / h_f).clamp(0.0, 1.0),
                        confidence: conf.clamp(0.0, 1.0),
                    }
                })
                .collect();
            let upper_body = full_body[..UPPER_BODY_KEYPOINTS].to_vec();
            SubjectTelemetry {
                subject_index,
                upper_body,
                full_body,
            }
        })
        .collect();

    TelemetryFrame {
        frame_id,
        timestamp_ns,
        subject_count: subjects.len(),
        subjects,
    }
}

fn draw_pixel(buf: &mut [u8], width: u32, height: u32, x: i32, y: i32, rgb: [u8; 3]) {
    if x >= 0 && y >= 0 && (x as u32) < width && (y as u32) < height {
        let idx = ((y as u32 * width + x as u32) * 3) as usize;
        if idx + 2 < buf.len() {
            buf[idx] = rgb[0];
            buf[idx + 1] = rgb[1];
            buf[idx + 2] = rgb[2];
        }
    }
}

fn draw_circle(buf: &mut [u8], width: u32, height: u32, cx: i32, cy: i32, r: i32, rgb: [u8; 3]) {
    for dy in -r..=r {
        for dx in -r..=r {
            if dx * dx + dy * dy <= r * r {
                draw_pixel(buf, width, height, cx + dx, cy + dy, rgb);
            }
        }
    }
}

fn draw_line(
    buf: &mut [u8],
    width: u32,
    height: u32,
    p0: (i32, i32),
    p1: (i32, i32),
    rgb: [u8; 3],
) {
    let (mut x, mut y) = p0;
    let (x1, y1) = p1;
    let dx = (x1 - x).abs();
    let dy = -(y1 - y).abs();
    let sx = if x < x1 { 1 } else { -1 };
    let sy = if y < y1 { 1 } else { -1 };
    let mut err = dx + dy;

    loop {
        draw_circle(buf, width, height, x, y, 1, rgb);
        if x == x1 && y == y1 {
            break;
        }
        let e2 = 2 * err;
        if e2 >= dy {
            err += dy;
            x += sx;
        }
        if e2 <= dx {
            err += dx;
            y += sy;
        }
    }
}

/// Draws COCO-17 skeleton joints & limbs onto an already-anonymized RGB24 buffer.
pub fn draw_skeleton_overlay(
    buf: &mut [u8],
    width: u32,
    height: u32,
    telemetry: &TelemetryFrame,
    kp_conf_threshold: f32,
) {
    let w_f = width as f32;
    let h_f = height as f32;
    let limb_rgb = [0, 220, 120];
    let joint_rgb = [255, 200, 40];

    for subj in &telemetry.subjects {
        if subj.full_body.len() < NUM_KEYPOINTS {
            continue;
        }
        for &(a, b) in &COCO_SKELETON_EDGES {
            let ka = &subj.full_body[a];
            let kb = &subj.full_body[b];
            if ka.confidence >= kp_conf_threshold && kb.confidence >= kp_conf_threshold {
                let x0 = (ka.x * w_f).round() as i32;
                let y0 = (ka.y * h_f).round() as i32;
                let x1 = (kb.x * w_f).round() as i32;
                let y1 = (kb.y * h_f).round() as i32;
                draw_line(buf, width, height, (x0, y0), (x1, y1), limb_rgb);
            }
        }
        for kp in &subj.full_body {
            if kp.confidence >= kp_conf_threshold {
                let x = (kp.x * w_f).round() as i32;
                let y = (kp.y * h_f).round() as i32;
                draw_circle(buf, width, height, x, y, 3, joint_rgb);
            }
        }
    }
}

fn max_row_confidence(tensor: &[f32], row: usize) -> f32 {
    let start = row * NUM_ANCHORS;
    let end = start + NUM_ANCHORS;
    if tensor.len() < end {
        return 0.0;
    }
    tensor[start..end].iter().copied().fold(0.0f32, f32::max)
}

/// Processes a single frame strictly fail-closed and wipes raw RAM before emitting output.
pub fn process_frame(
    mut raw: RawFrame,
    backend: &mut dyn InferenceBackend,
    cfg: &AnonymizeConfig,
) -> Option<ProcessOutcome> {
    let total_started = Instant::now();
    let tensor = letterbox_preprocess(&raw);
    let started = Instant::now();
    let infer_res = backend.infer(&tensor);
    let infer_ms = started.elapsed().as_millis() as u64;

    let outputs = match infer_res {
        Ok(out) if infer_ms <= cfg.max_inference_ms => out,
        Ok(_) => {
            tracing::warn!(
                frame_id = raw.frame_id,
                infer_ms,
                budget_ms = cfg.max_inference_ms,
                "Fail-closed: inference exceeded latency budget, dropping raw frame"
            );
            drop(tensor);
            drop(raw);
            return None;
        }
        Err(err) => {
            tracing::warn!(
                frame_id = raw.frame_id,
                %err,
                "Fail-closed: inference error, dropping raw frame"
            );
            drop(tensor);
            drop(raw);
            return None;
        }
    };

    let seg_candidates =
        decode_seg_candidates(&outputs.seg_boxes, cfg.conf_threshold, cfg.iou_threshold);
    let raw_mask =
        synthesize_person_mask(&seg_candidates, &outputs.seg_protos, &tensor, cfg.mask_threshold);
    let dilated = dilate_mask(&raw_mask, raw.width, raw.height, cfg.mask_dilation_px);
    let masked_pixels = dilated.iter().filter(|&&v| v != 0).count();

    // Overwrite all human pixels in-place inside volatile RAM before cloning out.
    apply_mask_inplace(&mut raw, &dilated);

    let pose_detections =
        decode_pose_detections(&outputs.pose_boxes, cfg.conf_threshold, cfg.iou_threshold);
    if tracing::enabled!(tracing::Level::DEBUG) {
        let max_seg_conf = max_row_confidence(&outputs.seg_boxes, 4);
        let max_pose_conf = max_row_confidence(&outputs.pose_boxes, 4);
        tracing::debug!(
            frame_id = raw.frame_id,
            seg_candidates = seg_candidates.len(),
            pose_detections = pose_detections.len(),
            max_seg_conf,
            max_pose_conf,
            masked_pixels,
            infer_ms,
            "Frame detection debug"
        );
    }
    let telemetry = build_telemetry(raw.frame_id, raw.timestamp_ns, &pose_detections, &tensor);

    let mut anonymized_buf = raw.data.as_slice().to_vec();
    let width = raw.width;
    let height = raw.height;
    let frame_id = raw.frame_id;
    let timestamp_ns = raw.timestamp_ns;

    // Guarantee raw buffer and f32 tensor are zeroed and dropped prior to encoding or MQTT emit.
    drop(tensor);
    drop(raw);

    draw_skeleton_overlay(&mut anonymized_buf, width, height, &telemetry, 0.25);
    let total_ms = total_started.elapsed().as_millis() as u64;

    Some(ProcessOutcome {
        anonymized: AnonymizedFrame {
            width,
            height,
            frame_id,
            timestamp_ns,
            data: anonymized_buf,
        },
        telemetry,
        infer_ms,
        total_ms,
        masked_pixels,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;
    use std::time::Duration;

    fn assert_zeroize_on_drop<T: ZeroizeOnDrop>() {}

    struct SyntheticOutputBackend {
        sleep_ms: u64,
        fail: bool,
    }

    impl InferenceBackend for SyntheticOutputBackend {
        fn infer(&mut self, _input: &InputTensor) -> Result<RawOutputs> {
            if self.sleep_ms > 0 {
                thread::sleep(Duration::from_millis(self.sleep_ms));
            }
            if self.fail {
                anyhow::bail!("simulated inference failure");
            }

            let mut seg_boxes = vec![0.0f32; (4 + NUM_COCO_CLASSES + NUM_MASK_PROTOS) * NUM_ANCHORS];
            let mut seg_protos = vec![-10.0f32; NUM_MASK_PROTOS * PROTO_SIZE * PROTO_SIZE];
            let mut pose_boxes = vec![0.0f32; (5 + NUM_KEYPOINTS * 3) * NUM_ANCHORS];

            // Anchor 0: person centered at (320, 320), size 200x300 in 640x640 space.
            seg_boxes[0] = 320.0;
            seg_boxes[NUM_ANCHORS] = 320.0;
            seg_boxes[2 * NUM_ANCHORS] = 200.0;
            seg_boxes[3 * NUM_ANCHORS] = 300.0;
            seg_boxes[4 * NUM_ANCHORS] = 0.92;
            seg_boxes[(4 + NUM_COCO_CLASSES) * NUM_ANCHORS] = 1.0;

            // Proto channel 0 high inside [55..105, 43..117] (centered in 160x160).
            for py in 43..117 {
                for px in 55..105 {
                    seg_protos[py * PROTO_SIZE + px] = 10.0;
                }
            }

            // Pose anchor 0: same person with 17 keypoints.
            pose_boxes[0] = 320.0;
            pose_boxes[NUM_ANCHORS] = 320.0;
            pose_boxes[2 * NUM_ANCHORS] = 200.0;
            pose_boxes[3 * NUM_ANCHORS] = 300.0;
            pose_boxes[4 * NUM_ANCHORS] = 0.91;
            for k in 0..NUM_KEYPOINTS {
                let base = (5 + k * 3) * NUM_ANCHORS;
                pose_boxes[base] = 300.0 + (k as f32) * 2.0;
                pose_boxes[base + NUM_ANCHORS] = 220.0 + (k as f32) * 10.0;
                pose_boxes[base + 2 * NUM_ANCHORS] = 0.95;
            }

            Ok(RawOutputs {
                seg_boxes,
                seg_protos,
                pose_boxes,
            })
        }
    }

    #[test]
    fn zeroize_traits_and_explicit_wipe() {
        assert_zeroize_on_drop::<RawFrame>();
        assert_zeroize_on_drop::<InputTensor>();

        let mut frame = RawFrame::new(4, 4, 1, 100, vec![255u8; 4 * 4 * 3]);
        let mut tensor = letterbox_preprocess(&frame);

        frame.zeroize();
        tensor.zeroize();

        assert!(frame.data.iter().all(|&b| b == 0));
        assert!(tensor.data.iter().all(|&f| f == 0.0));
    }

    #[test]
    fn letterbox_preserves_aspect_ratio_and_maps_coordinates() {
        let mut rgb = vec![0u8; 1920 * 1080 * 3];
        // Paint pixel (960, 540) bright red.
        let center_idx = (540 * 1920 + 960) * 3;
        rgb[center_idx] = 255;

        let raw = RawFrame::new(1920, 1080, 1, 42, rgb);
        let tensor = letterbox_preprocess(&raw);

        assert!((tensor.scale - (640.0 / 1920.0)).abs() < 1e-6);
        assert_eq!(tensor.pad_x, 0);
        assert_eq!(tensor.pad_y, 140);

        // Top padding bar must be letterbox grey.
        assert!((tensor.data[0] - LETTERBOX_PAD_VAL).abs() < 1e-5);

        let sx = model_to_source_x(320.0, tensor.pad_x, tensor.scale, tensor.src_width);
        let sy = model_to_source_y(320.0, tensor.pad_y, tensor.scale, tensor.src_height);
        assert!((sx - 960.0).abs() < 2.0);
        assert!((sy - 540.0).abs() < 2.0);
    }

    #[test]
    fn dilate_mask_expands_by_radius_and_respects_bounds() {
        let w = 9;
        let h = 9;
        let mut mask = vec![0u8; (w * h) as usize];
        mask[4 * w as usize + 4] = 1; // single center pixel
        mask[0] = 1; // top-left corner boundary check

        let dilated = dilate_mask(&mask, w, h, 2);
        // Center pixel should expand to [2..=6] x [2..=6]
        assert_eq!(dilated[2 * w as usize + 2], 1);
        assert_eq!(dilated[6 * w as usize + 6], 1);
        assert_eq!(dilated[w as usize + 4], 0);
        assert_eq!(dilated[7 * w as usize + 4], 0);
        // Corner pixel should expand to [0..=2] x [0..=2]
        assert_eq!(dilated[2 * w as usize + 2], 1);
        assert_eq!(dilated[3], 0);
    }

    #[test]
    fn nms_suppresses_overlapping_detections_and_keeps_distinct() {
        let make_pose = |x1: f32, conf: f32| -> Vec<f32> {
            let mut v = vec![0.0f32; (5 + NUM_KEYPOINTS * 3) * NUM_ANCHORS];
            v[0] = x1 + 50.0;
            v[NUM_ANCHORS] = 200.0;
            v[2 * NUM_ANCHORS] = 100.0;
            v[3 * NUM_ANCHORS] = 200.0;
            v[4 * NUM_ANCHORS] = conf;
            v
        };

        let mut pose_boxes = make_pose(100.0, 0.9);
        // Overlapping duplicate on anchor 1 with lower confidence
        pose_boxes[1] = 155.0;
        pose_boxes[NUM_ANCHORS + 1] = 200.0;
        pose_boxes[2 * NUM_ANCHORS + 1] = 100.0;
        pose_boxes[3 * NUM_ANCHORS + 1] = 200.0;
        pose_boxes[4 * NUM_ANCHORS + 1] = 0.7;

        // Distinct person far to the right on anchor 2
        pose_boxes[2] = 450.0;
        pose_boxes[NUM_ANCHORS + 2] = 200.0;
        pose_boxes[2 * NUM_ANCHORS + 2] = 100.0;
        pose_boxes[3 * NUM_ANCHORS + 2] = 200.0;
        pose_boxes[4 * NUM_ANCHORS + 2] = 0.8;

        let kept = decode_pose_detections(&pose_boxes, 0.35, 0.45);
        assert_eq!(kept.len(), 2);
        assert!(kept[0].bbox.x1 < kept[1].bbox.x1);
    }

    #[test]
    fn segmentation_wipe_produces_zero_variance_inside_mask_and_preserves_background() {
        let w = 320u32;
        let h = 240u32;
        let mut rgb = vec![0u8; (w * h * 3) as usize];
        // Fill frame with a high-variance pattern
        for (i, byte) in rgb.iter_mut().enumerate() {
            *byte = ((i * 37) % 251) as u8;
        }
        let bg_sample_before = [rgb[0], rgb[1], rgb[2]];

        let raw = RawFrame::new(w, h, 7, 123_456, rgb);
        let mut backend = SyntheticOutputBackend {
            sleep_ms: 0,
            fail: false,
        };
        let cfg = AnonymizeConfig {
            mask_dilation_px: 4,
            max_inference_ms: 500,
            ..Default::default()
        };

        // Run only segmentation overwrite (without skeleton overlay) via helper check
        let tensor = letterbox_preprocess(&raw);
        let out = backend.infer(&tensor).unwrap();
        let seg = decode_seg_candidates(&out.seg_boxes, cfg.conf_threshold, cfg.iou_threshold);
        let mask = synthesize_person_mask(&seg, &out.seg_protos, &tensor, cfg.mask_threshold);
        let dilated = dilate_mask(&mask, w, h, cfg.mask_dilation_px);

        let mut raw_check = RawFrame::new(w, h, 7, 123_456, raw.data.as_slice().to_vec());
        apply_mask_inplace(&mut raw_check, &dilated);

        let mut masked_pixels = 0usize;
        for (idx, &fg) in dilated.iter().enumerate().take((w * h) as usize) {
            if fg != 0 {
                masked_pixels += 1;
                assert_eq!(
                    &raw_check.data[idx * 3..idx * 3 + 3],
                    &ANON_RGB,
                    "masked pixel must have zero variance from (128,128,128)"
                );
            }
        }
        assert!(masked_pixels > 1000);
        // Top-left corner outside human box must remain untouched
        assert_eq!(dilated[0], 0);
        assert_eq!(raw_check.data[0..3], bg_sample_before);

        // Also run full process_frame and verify normalized telemetry
        let outcome = process_frame(raw, &mut backend, &cfg).expect("frame processed");
        let telem = &outcome.telemetry;
        assert!(outcome.masked_pixels > 1000);
        assert_eq!(telem.frame_id, 7);
        assert_eq!(telem.timestamp_ns, 123_456);
        assert_eq!(telem.subject_count, 1);
        assert_eq!(telem.subjects[0].subject_index, 0);
        assert_eq!(telem.subjects[0].upper_body.len(), UPPER_BODY_KEYPOINTS);
        assert_eq!(telem.subjects[0].full_body.len(), NUM_KEYPOINTS);
        for kp in &telem.subjects[0].full_body {
            assert!((0.0..=1.0).contains(&kp.x));
            assert!((0.0..=1.0).contains(&kp.y));
        }
    }

    #[test]
    fn fail_closed_drops_frame_on_error_or_timeout() {
        let make_raw = || RawFrame::new(320, 240, 1, 99, vec![200u8; 320 * 240 * 3]);
        let cfg = AnonymizeConfig {
            max_inference_ms: 10,
            ..Default::default()
        };

        let mut err_backend = SyntheticOutputBackend {
            sleep_ms: 0,
            fail: true,
        };
        assert!(process_frame(make_raw(), &mut err_backend, &cfg).is_none());

        let mut slow_backend = SyntheticOutputBackend {
            sleep_ms: 25,
            fail: false,
        };
        assert!(process_frame(make_raw(), &mut slow_backend, &cfg).is_none());
    }
}
