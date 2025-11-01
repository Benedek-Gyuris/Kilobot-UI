import streamlit as st
import subprocess, sys, shutil, time, binascii
import serial, serial.tools.list_ports
from pathlib import Path

st.set_page_config(page_title="Kilobot Controller", layout="wide")

# ---------- Constants: keep these in sync with your ohc.h ----------
PACKET_HEADER = 0x55
PAGE_SIZE     = 128
PACKET_SIZE   = (PAGE_SIZE+4)

# Packet types (copy the exact values from ohc.h)
PACKET_STOP              = 0
PACKET_LEDTOGGLE         = 1
PACKET_FORWARDMSG        = 2
PACKET_FORWARDRAWMSG     = 3
PACKET_BOOTPAGE          = 4
PACKET_GPSFRAME          = 5
PACKET_FORWARDMSGSINGLE  = 6
# ------------------------------------------------------------------


# ---- AVRISPmkII detection helpers --------------------------------
def _run(cmd, timeout=4):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))

def detect_avrispmkII(avrdude_part="m328p"):
    """
    Returns dict:
      {
        "found": bool,
        "method": "usb" | "serial" | None,
        "port": "usb" or "/dev/ttyS5" or "COM5" or None,
        "stdout": "...",
        "stderr": "..."
      }
    """
    exe = shutil.which("avrdude")
    if not exe:
        return {"found": False, "method": None, "port": None, "stdout": "", "stderr": "avrdude not found on PATH"}

    # 1) Try raw USB (typical for AT90USB AVRISPmkII clones on Windows/libusb)
    usb_cmd = [exe, "-c", "avrispmkII", "-P", "usb", "-p", avrdude_part, "-v"]
    res = _run(usb_cmd, timeout=4)
    if res.returncode == 0 or "Found" in res.stderr or "AVRISP" in (res.stdout + res.stderr):
        return {"found": True, "method": "usb", "port": "usb", "stdout": res.stdout, "stderr": res.stderr}

    # 2) Try serial ports (some clones enumerate as CDC/COM)
    ports = list_ports()
    tried = []
    for p in ports:
        tried.append(p)
        ser_cmd = [exe, "-c", "avrispmkII", "-P", p, "-p", avrdude_part, "-v"]
        res = _run(ser_cmd, timeout=4)
        if res.returncode == 0 or "Found" in res.stderr or "AVRISP" in (res.stdout + res.stderr):
            return {"found": True, "method": "serial", "port": p, "stdout": res.stdout, "stderr": res.stderr}

    # 3) Nothing found
    return {
        "found": False, "method": None, "port": None,
        "stdout": "", "stderr": "No AVRISPmkII detected via usb or serial. Tried: " + ", ".join(tried)
    }
# --------------------------------------------------------------------

def list_ports():
    return [p.device for p in serial.tools.list_ports.comports()]

def build_packet(packet_type: int, payload: bytes) -> bytes:
    """Build a PACKET_SIZE-byte frame:
       [HEADER][TYPE][payload ...][pad ...][checksum-adjust to make XOR==0]"""
    if len(payload) > (PACKET_SIZE - 2):
        raise ValueError("Payload too large for frame")

    frame = bytearray(PACKET_SIZE)
    frame[0] = PACKET_HEADER
    frame[1] = packet_type
    frame[2:2+len(payload)] = payload

    # The ISR checks that XOR of all bytes in the frame == 0
    x = 0
    for b in frame:
        x ^= b
    # If XOR != 0, adjust the last byte to make XOR 0
    frame[-1] ^= x
    return bytes(frame)

def run_avrdude(part: str, programmer: str, port: str, hex_path: Path, extra_args=None):
    exe = shutil.which("avrdude")
    if not exe:
        raise RuntimeError("avrdude not found on PATH")
    cmd = [exe, "-p", part, "-c", programmer]
    if port:
        cmd += ["-P", port]
    if extra_args:
        cmd += extra_args
    cmd += ["-U", f"flash:w:{hex_path}:i"]
    st.code(" ".join(cmd), language="bash")
    cp = subprocess.run(cmd, capture_output=True, text=True)
    return cp

def list_ports_labeled():
    items = []
    for p in serial.tools.list_ports.comports():
        label = f"{p.device} — {p.description or ''}".strip()
        items.append((label, p.device))
    return items

def intel_hex_to_pages(hex_bytes: bytes, page_size: int):
    """Very small Intel HEX loader: returns dict(page_addr -> page_bytes).
       Assume standard 0x00 records and contiguous addressing for 328P apps."""
    pages = {}
    mem = {}
    for line in hex_bytes.splitlines():
        if not line.strip():
            continue
        line = line.strip()
        if not line.startswith(b":"):
            continue
        cnt = int(line[1:3], 16)
        addr = int(line[3:7], 16)
        rect = int(line[7:9], 16)
        data = bytes.fromhex(line[9:9+2*cnt].decode())
        # ignore checksum at end
        if rect == 0x00:  # data
            for i, b in enumerate(data):
                mem[addr + i] = b
        elif rect in (0x01, 0x04):  # EOF or extended addr; minimal support
            continue

    if not mem:
        return {}

    min_addr = min(mem.keys())
    max_addr = max(mem.keys())
    # pack into fixed-size pages
    addr = (min_addr // page_size) * page_size
    while addr <= max_addr:
        page = bytearray([0xFF] * page_size)
        for i in range(page_size):
            if (addr + i) in mem:
                page[i] = mem[addr + i]
        pages[addr // page_size] = bytes(page)
        addr += page_size
    return pages

st.title("Kilobot Controller — Python")

tab1, tab2 = st.tabs(["Flash", "OHC Control"])

with tab1:
    st.subheader("Flash via AVRISPmkII (avrdude)")

    detect_col, _, _ = st.columns([1,1,1])
    with detect_col:
        if st.button("Detect Programmer"):
            det = detect_avrispmkII(avrdude_part="m328p")
            st.session_state["avrdude_detect"] = det

    det = st.session_state.get("avrdude_detect", {})
    status = "Not detected"
    if det.get("found"):
        status = f"Detected on **{det['method']}** ({det['port']})"
        st.success(status)
    else:
        st.info(status)

    colA, colB, colC = st.columns(3)
    with colA:
        target = st.selectbox("Target MCU", ["ATmega328P (m328p)", "ATmega328 (m328)"])
    with colB:
        # auto-fill programmer string
        default_prog = "avrispmkII"
        programmer = st.text_input("Programmer", det.get("method") == "serial" and default_prog or default_prog)
    with colC:
        # choose usb vs port based on detection
        use_usb_detected = det.get("method") == "usb"
        use_usb = st.checkbox("USB", value=use_usb_detected)

    # port input: if detection found serial, prefill that, else leave blank
    port_default = det.get("method") == "serial" and det.get("port") or ""
    port = "" if use_usb else st.text_input("Port (e.g., COM7 or /dev/ttyS7)", port_default)

    # show low-level avrdude log if detection ran
    if det:
        with st.expander("Detection log"):
            st.text(det.get("stdout", "") + "\n" + det.get("stderr", ""))

with tab2:
    st.subheader("OHC Serial Control")

    # Port listing with nice labels
    labeled = list_ports_labeled()            # [(label, device), ...]
    options = [lbl for lbl, _ in labeled]
    default_index = 0 if options else None

    # Unique keys so Streamlit doesn't collide
    choice = st.selectbox("Serial port (OHC)", options, index=default_index, key="ohc_port_select")
    sel_port = dict(labeled).get(choice, None)

    baud = st.number_input("Baud", min_value=9600, max_value=2_000_000,
                           value=38400, step=1200, key="ohc_baud_input")

    col1, col2, col3, col4 = st.columns(4)

    if "ser" not in st.session_state:
        st.session_state.ser = None

    def ensure_serial():
        if not sel_port:
            st.warning("Select a serial port.")
            return None
        # Reuse existing handle if same port & baud
        ser = st.session_state.ser
        if ser and ser.port == sel_port and ser.baudrate == baud:
            return ser
        # (Re)open
        try:
            if ser:
                ser.close()
        except Exception:
            pass
        try:
            new_ser = serial.Serial(sel_port, baudrate=int(baud), timeout=0.2)
            st.session_state.ser = new_ser
            return new_ser
        except Exception as e:
            st.error(f"Failed to open {sel_port}: {e}")
            return None

    # Connected badge
    if st.session_state.get("ser"):
        st.success(f"Connected: {st.session_state.ser.port} @ {st.session_state.ser.baudrate}")

    with col1:
        if st.button("Toggle LEDs", key="btn_toggle"):
            ser = ensure_serial()
            if ser:
                ser.write(build_packet(PACKET_LEDTOGGLE, b""))
                st.success("LED toggle sent.")

    with col2:
        if st.button("Stop", key="btn_stop"):
            ser = ensure_serial()
            if ser:
                ser.write(build_packet(PACKET_STOP, b""))
                st.info("Stop sent.")

    st.divider()
    st.markdown("#### Program Kilobots via OHC (bootload)")

    page_size = st.number_input("Page size (bytes, SPM_PAGESIZE)",
                                min_value=64, max_value=512, value=128, step=64,
                                key="ohc_page_size")
    khex = st.file_uploader("Kilobot application .hex to stream via OHC",
                            type=["hex"], key="kilobot_hex")

    if st.button("Bootload via OHC", key="btn_bootload", disabled=khex is None):
        ser = ensure_serial()
        if ser:
            hex_bytes = khex.getvalue()
            pages = intel_hex_to_pages(hex_bytes, page_size)
            if not pages:
                st.error("No data parsed from HEX.")
            else:
                with st.spinner(f"Streaming {len(pages)} pages…"):
                    for page_addr, page in pages.items():
                        payload = bytes([page_addr & 0xFF]) + page  # [addr][SPM_PAGE bytes]
                        pkt = build_packet(PACKET_BOOTPAGE, payload)
                        ser.write(pkt)
                        time.sleep(0.01)  # tune as needed
                st.success("Bootload stream sent.")
