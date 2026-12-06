use std::env;
use std::path::PathBuf;

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=cpp/trt_shim.cpp");

    if env::var_os("CARGO_FEATURE_TENSORRT").is_none() {
        return;
    }

    let trt_inc = PathBuf::from(
        env::var("TENSORRT_INCLUDE_DIR")
            .expect("TENSORRT_INCLUDE_DIR must be set when building with --features tensorrt"),
    );
    let trt_lib = PathBuf::from(
        env::var("TENSORRT_LIB_DIR")
            .expect("TENSORRT_LIB_DIR must be set when building with --features tensorrt"),
    );
    let cuda_inc = PathBuf::from(
        env::var("CUDA_INCLUDE_DIR")
            .expect("CUDA_INCLUDE_DIR must be set when building with --features tensorrt"),
    );
    let cuda_lib = PathBuf::from(
        env::var("CUDA_LIB_DIR")
            .expect("CUDA_LIB_DIR must be set when building with --features tensorrt"),
    );

    let mut build = cc::Build::new();
    build
        .cpp(true)
        .flag_if_supported("-std=c++17")
        .flag_if_supported("-O2")
        .include(&trt_inc)
        .include(&cuda_inc);

    if let Some(crt_inc) = env::var_os("CUDA_CRT_INCLUDE_DIR") {
        build.include(PathBuf::from(crt_inc));
    }

    build.file("cpp/trt_shim.cpp").compile("trt_shim");

    println!("cargo:rustc-link-search=native={}", trt_lib.display());
    println!("cargo:rustc-link-search=native={}", cuda_lib.display());
    println!("cargo:rustc-link-lib=nvinfer");
    println!("cargo:rustc-link-lib=nvonnxparser");
    println!("cargo:rustc-link-lib=cudart");
    println!("cargo:rustc-link-lib=stdc++");
}
