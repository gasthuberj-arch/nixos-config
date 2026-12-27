import platform
import streamlit as st

st.set_page_config(page_title="Homelab CPU Space", layout="centered")
st.title("Homelab Streamlit Space")
st.caption("CPU-only Space — runs even while the RX 6700 XT is reserved for gaming.")

name = st.text_input("Your name", value="Johannes")
if st.button("Say hi"):
    st.success(f"Hello {name}! Running on Python {platform.python_version()}.")
