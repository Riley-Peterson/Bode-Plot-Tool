"""
Bode Plot Generator Backend
Flask server that controls:
  - Koolertron AWG (serial/USB)
  - Siglent SDS804X HD oscilloscope (VISA/LAN/USB)
"""

import os
import csv
import time
import math
import json
import threading
import serial
import serial.tools.list_ports
import numpy as np
import pyvisa
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from flask_socketio import SocketIO, emit

# ── App setup ────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder="frontend")
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# ── Global instrument handles ─────────────────────────────────────────────────
awg_serial: serial.Serial | None = None
scope_visa = None          # pyvisa resource
rm = pyvisa.ResourceManager()

# ── Sweep state ───────────────────────────────────────────────────────────────
sweep_running = False
sweep_thread: threading.Thread | None = None

# ── Scope recording state ─────────────────────────────────────────────────────
scope_record_running = False
scope_record_thread: threading.Thread | None = None
scope_record_data: list[dict] = []

# =============================================================================
# KOOLERTRON AWG  (serial helper functions)
# =============================================================================

def awg_connect(port: str, baud: int = 115200) -> dict:
    """Open serial connection to Koolertron AWG."""
    global awg_serial
    try:
        if awg_serial and awg_serial.is_open:
            awg_serial.close()
        awg_serial = serial.Serial(
            port=port,
            baudrate=baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=2,
        )
        time.sleep(0.2)
        return {"ok": True, "message": f"Connected to AWG on {port}"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def awg_disconnect() -> dict:
    global awg_serial
    try:
        if awg_serial and awg_serial.is_open:
            awg_set_output(False, 1)
            awg_set_output(False, 2)
            awg_serial.close()
        awg_serial = None
        return {"ok": True, "message": "AWG disconnected"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


# ── Koolertron register map (verified via register dump) ─────────────────────
# w20 = output control  → :w20=<ch1>,<ch2>.   (1=ON, 0=OFF)
# w21 = CH1 waveform    → :w21=<code>.         (0=Sine, 1=Square, 2=Ramp, 3=Pulse, …)
# w22 = CH2 waveform    → :w22=<code>.         (same codes as w21 — unverified, likely correct)
# w23 = CH1 frequency   → :w23=<hz*100>,0.     (value in 0.01 Hz steps)
# w24 = CH2 frequency   → :w24=<hz*100>,0.     (unverified, assumed mirrors w23)
# w25 = CH1 amplitude   → :w25=<mV>.           (value in millivolts)
# w26 = CH2 amplitude   → :w26=<mV>.           (unverified, assumed mirrors w25)

# Waveform codes verified by register dump on physical device
WAVEFORM_CODES = {
    "SINE":        0,
    "SQUARE":      1,
    "PULSE":       2,
    "TRIANGLE":    3,
    "PARTIALSINE": 4,
    "CMOS":        5,
    "DC":          6,
    "HALFWAVE":    7,
    "FULLWAVE":    8,
    "POSLADDER":   9,
    "NEGLADDER":   10,
    "NOISE":       11,
    "EXPRISE":     12,
    "EXPDECAY":    13,
    "MULTITONE":   14,
    "SINC":        15,
    "LORENZ":      16,
}

# Track output state so w20 can set both channels atomically
_awg_output_state = [0, 0]   # index 0 = CH1, index 1 = CH2


def awg_send_cmd(cmd: str) -> str:
    """
    Send a raw register command to the Koolertron AWG.

    Protocol quirks discovered by testing:
      1. The device needs CR (\\r) and LF (\\n) sent as separate writes with a
         deliberate pause in between — exactly like pressing Ctrl+M, waiting,
         then Ctrl+J in PuTTY.  Sending \\r\\n as one chunk is too fast.
      2. Any leftover bytes in the RX buffer from a previous response must be
         discarded before sending the next command, otherwise the device reads
         a garbled command and silently does the wrong thing.
      3. A short post-command settling delay prevents the next call from
         stepping on this command's execution.
    """
    global awg_serial
    if not awg_serial or not awg_serial.is_open:
        raise IOError("AWG not connected")

    # 1. Discard any stale bytes in the receive buffer
    awg_serial.reset_input_buffer()

    # 2. Send the command body + CR, then flush
    body = cmd.rstrip("\r\n")
    awg_serial.write((body + "\r").encode("ascii"))
    awg_serial.flush()

    # 3. Pause between CR and LF — firmware requires this gap
    time.sleep(0.15)

    # 4. Send LF to execute
    awg_serial.write(b"\n")
    awg_serial.flush()

    # 5. Wait for "ok\r\n" response (up to 1 s)
    resp = b""
    deadline = time.time() + 1.0
    while time.time() < deadline:
        waiting = awg_serial.in_waiting
        if waiting:
            resp += awg_serial.read(waiting)
            if b"\n" in resp:
                break
        time.sleep(0.01)

    # 6. Small settling gap before the next command
    time.sleep(0.05)

    return resp.decode("ascii", errors="ignore").strip()


def awg_set_frequency(freq_hz: float, channel: int = 1) -> bool:
    """
    Set output frequency.
    Register: w23 (CH1) or w24 (CH2).
    Value = freq_hz * 100  (0.01 Hz resolution).
    Format: :w23=<value>,0.
    Example: 10 kHz → :w23=1000000,0.
    """
    try:
        reg = 23 if channel == 1 else 24   # w24 for CH2 (unverified)
        value = int(round(freq_hz * 100))
        awg_send_cmd(f":w{reg}={value},0.")
        return True
    except Exception:
        return False


def awg_set_amplitude(vpp: float, channel: int = 1) -> bool:
    """
    Set Vpp amplitude.
    Register: w25 (CH1) or w26 (CH2).
    Value in millivolts (integer).
    Format: :w25=<mV>.
    Example: 5 Vpp → :w25=5000.
    """
    try:
        reg = 25 if channel == 1 else 26   # w26 for CH2 (unverified)
        mv = int(round(vpp * 1000))
        awg_send_cmd(f":w{reg}={mv}.")
        return True
    except Exception:
        return False


def awg_set_waveform(waveform: str = "SINE", channel: int = 1) -> bool:
    """
    Set waveform type.
    Register: w21 (CH1) or w22 (CH2).
    Code: 0=Sine, 1=Square, 2=Ramp, 3=Pulse, 4=Noise, 5=Arb.
    Format: :w21=<code>.
    """
    try:
        reg  = 21 if channel == 1 else 22  # w22 for CH2 (unverified)
        code = WAVEFORM_CODES.get(waveform.upper(), 0)
        awg_send_cmd(f":w{reg}={code}.")
        return True
    except Exception:
        return False


def awg_set_output(enabled: bool, channel: int = 1) -> bool:
    """
    Enable or disable a channel output.
    Register w20 controls BOTH channels atomically:  :w20=<ch1>,<ch2>.
    State is tracked in _awg_output_state so the other channel is preserved.
    """
    global _awg_output_state
    try:
        _awg_output_state[channel - 1] = 1 if enabled else 0
        awg_send_cmd(f":w20={_awg_output_state[0]},{_awg_output_state[1]}.")
        return True
    except Exception:
        return False

# =============================================================================
# SIGLENT SDS804X HD  (VISA/SCPI helper functions)
# =============================================================================

def scope_connect(resource_str: str) -> dict:
    """
    Connect to Siglent SDS804X HD via VISA.
    resource_str examples:
      USB0::0xF4ED::0xEE3A::SDS804XHDXXXXXXXX::INSTR   (USB)
      TCPIP::192.168.1.100::INSTR                        (LAN/VXI-11)
    """
    global scope_visa
    try:
        if scope_visa is not None:
            try:
                scope_visa.close()
            except Exception:
                pass
        scope_visa = rm.open_resource(resource_str)
        scope_visa.timeout = 10000          # 10 s
        scope_visa.write_termination = "\n"
        scope_visa.read_termination = "\n"
        idn = scope_visa.query("*IDN?").strip()
        return {"ok": True, "message": f"Connected: {idn}"}
    except Exception as e:
        scope_visa = None
        return {"ok": False, "message": str(e)}


def scope_disconnect() -> dict:
    global scope_visa
    try:
        if scope_visa is not None:
            scope_visa.close()
        scope_visa = None
        return {"ok": True, "message": "Scope disconnected"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def scope_write(cmd: str) -> bool:
    if scope_visa is None:
        raise IOError("Scope not connected")
    scope_visa.write(cmd)
    return True


def scope_query(cmd: str) -> str:
    if scope_visa is None:
        raise IOError("Scope not connected")
    return scope_visa.query(cmd).strip()


def scope_measure_vpp(channel: int = 1) -> float:
    """Return Vpp measured on the given channel (Volts)."""
    raw = scope_query(f":MEASure:ITEM? PKPK,C{channel}")
    # SDS returns value+unit string like "2.50000E+00V" or just the number
    raw = raw.replace("V", "").strip()
    return float(raw)


def scope_measure_frequency(channel: int = 1) -> float:
    """Return frequency measured on the given channel (Hz)."""
    raw = scope_query(f":MEASure:ITEM? FREQ,C{channel}")
    raw = raw.replace("Hz", "").replace("HZ", "").strip()
    return float(raw)


def scope_measure_phase(ch1: int = 1, ch2: int = 2) -> float:
    """
    Return phase difference between ch1 and ch2 in degrees.
    Positive = ch2 lags ch1.
    """
    raw = scope_query(f":MEASure:ITEM? PHA,C{ch1}-C{ch2}")
    raw = raw.replace("°", "").replace("deg", "").strip()
    return float(raw)


def scope_auto_scale() -> bool:
    """Trigger the scope's auto-setup."""
    scope_write(":AUToset EXECute")
    time.sleep(3.0)   # wait for auto-scale to settle
    return True


def scope_set_timebase(freq_hz: float) -> bool:
    """
    Choose a sensible timebase so roughly 3–5 cycles are visible.
    SDS command:  :TIMebase:SCALe <sec/div>
    """
    if freq_hz <= 0:
        return False
    period = 1.0 / freq_hz
    # show ~3 cycles across 10 divisions
    tdiv = (3 * period) / 10.0
    # round to nearest decade step
    exp = math.floor(math.log10(tdiv))
    mant = tdiv / (10 ** exp)
    for nice in [1, 2, 5, 10]:
        if mant <= nice:
            mant = nice
            break
    tdiv_rounded = mant * (10 ** exp)
    scope_write(f":TIMebase:SCALe {tdiv_rounded:.2E}")
    return True

# =============================================================================
# BODE SWEEP
# =============================================================================

# Storage for last completed sweep
bode_results: list[dict] = []

def run_bode_sweep(params: dict):
    """
    Background thread that steps through frequencies, drives the AWG,
    measures the scope, and emits real-time progress via Socket.IO.

    params keys:
      freq_start   – Hz  (float)
      freq_stop    – Hz  (float)
      points       – number of log-spaced points (int)
      amplitude    – Vpp output from AWG (float)
      awg_channel  – AWG output channel (int, default 1)
      ref_channel  – scope channel for AWG reference signal (int, default 1)
      dut_channel  – scope channel for DUT output signal (int, default 2)
      settle_ms    – extra settle time per step in ms (int, default 100)
      auto_scale   – run scope auto-scale at first step (bool)
    """
    global sweep_running, bode_results

    freq_start  = float(params.get("freq_start", 10))
    freq_stop   = float(params.get("freq_stop", 1e6))
    points      = int(params.get("points", 50))
    amplitude   = float(params.get("amplitude", 1.0))
    awg_ch      = int(params.get("awg_channel", 1))
    ref_ch      = int(params.get("ref_channel", 1))
    dut_ch      = int(params.get("dut_channel", 2))
    settle_ms   = int(params.get("settle_ms", 100))
    do_auto     = bool(params.get("auto_scale", False))

    freqs = np.logspace(math.log10(freq_start), math.log10(freq_stop), points)
    bode_results = []

    try:
        # Configure AWG waveform & amplitude once
        awg_set_waveform("SINE", awg_ch)
        awg_set_amplitude(amplitude, awg_ch)
        awg_set_output(True, awg_ch)

        socketio.emit("sweep_status", {"state": "running", "total": points, "done": 0})

        for idx, freq in enumerate(freqs):
            if not sweep_running:
                socketio.emit("sweep_status", {"state": "aborted"})
                break

            # ── Set frequency ──────────────────────────────────────────────
            awg_set_frequency(freq, awg_ch)
            scope_set_timebase(freq)
            time.sleep(settle_ms / 1000.0)

            if idx == 0 and do_auto:
                scope_auto_scale()

            # ── Measure ────────────────────────────────────────────────────
            try:
                vpp_ref = scope_measure_vpp(ref_ch)
                vpp_dut = scope_measure_vpp(dut_ch)
                phase   = scope_measure_phase(ref_ch, dut_ch)
            except Exception as meas_err:
                socketio.emit("sweep_error", {"freq": freq, "error": str(meas_err)})
                # Store NaN so the frequency appears in CSV with error flag
                vpp_ref, vpp_dut, phase = float("nan"), float("nan"), float("nan")

            # ── Gain (dB) ──────────────────────────────────────────────────
            if vpp_ref > 0 and not math.isnan(vpp_ref) and not math.isnan(vpp_dut):
                gain_db = 20 * math.log10(vpp_dut / vpp_ref)
            else:
                gain_db = float("nan")

            row = {
                "freq_hz":  round(freq, 6),
                "vpp_ref":  round(vpp_ref, 6),
                "vpp_dut":  round(vpp_dut, 6),
                "gain_db":  round(gain_db, 4) if not math.isnan(gain_db) else None,
                "phase_deg": round(phase, 4)  if not math.isnan(phase)   else None,
            }
            bode_results.append(row)

            socketio.emit("sweep_point", row)
            socketio.emit("sweep_progress", {"done": idx + 1, "total": points, "freq_hz": float(freq)})
            socketio.emit("sweep_status", {
                "state": "running", "total": points,
                "done": idx + 1, "percent": round(100 * (idx + 1) / points, 1),
            })

        else:
            # Loop completed normally
            awg_set_output(False, awg_ch)
            socketio.emit("sweep_done", {"points": len(bode_results)})
            socketio.emit("sweep_status", {"state": "complete", "total": points,
                                           "done": points, "percent": 100})

    except Exception as e:
        socketio.emit("sweep_status", {"state": "error", "message": str(e)})
    finally:
        sweep_running = False

# =============================================================================
# FLASK ROUTES  –  Instrument connection
# =============================================================================

@app.route("/")
def index():
    return send_from_directory("frontend", "index.html")

@app.route("/api/ports", methods=["GET"])
def list_serial_ports():
    ports = [p.device for p in serial.tools.list_ports.comports()]
    return jsonify({"ports": ports})


@app.route("/api/visa_resources", methods=["GET"])
def list_visa_resources():
    try:
        resources = list(rm.list_resources())
    except Exception:
        resources = []
    return jsonify({"resources": resources})


@app.route("/static/app.js")
def serve_appjs():
    return send_from_directory("frontend", "app.js")


@app.route("/api/awg/connect", methods=["POST"])
def connect_awg():
    data = request.get_json(force=True)
    port = data.get("port", "")
    baud = int(data.get("baud", 115200))
    if not port:
        return jsonify({"ok": False, "message": "port required"}), 400
    result = awg_connect(port, baud)
    return jsonify(result), (200 if result["ok"] else 500)


@app.route("/api/awg/disconnect", methods=["POST"])
def disconnect_awg():
    return jsonify(awg_disconnect())


@app.route("/api/awg/set", methods=["POST"])
@app.route("/api/awg/configure", methods=["POST"])
def set_awg():
    data = request.get_json(force=True)
    ch = int(data.get("channel", 1))
    errors = []
    if "waveform" in data:
        if not awg_set_waveform(data["waveform"], ch): errors.append("waveform")
    if "frequency" in data:
        if not awg_set_frequency(float(data["frequency"]), ch): errors.append("freq")
    if "amplitude" in data:
        if not awg_set_amplitude(float(data["amplitude"]), ch): errors.append("ampl")
    # offset / duty_cycle registers not yet verified — skip silently
    # TODO: add when register addresses are confirmed via dump
    if "output" in data:
        if not awg_set_output(bool(data["output"]), ch): errors.append("output")
    return jsonify({"ok": not errors, "errors": errors})


@app.route("/api/awg/output", methods=["POST"])
def awg_output_route():
    data = request.get_json(force=True)
    ch = int(data.get("channel", 1))
    on = bool(data.get("on", False))
    ok = awg_set_output(on, ch)
    return jsonify({"ok": ok})


@app.route("/api/awg/raw", methods=["POST"])
def awg_raw():
    data = request.get_json(force=True)
    cmd = data.get("command", data.get("cmd", ""))
    if not cmd:
        return jsonify({"ok": False, "error": "command required"}), 400
    try:
        resp = awg_send_cmd(cmd)
        return jsonify({"ok": True, "response": resp})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/awg/debug_waveform", methods=["POST"])
def awg_debug_waveform():
    """
    Diagnostic endpoint — returns the exact bytes that would be sent to set
    a waveform, without actually sending them.  Use the Raw Command console
    or curl to call this and verify the command construction is correct.
    """
    data = request.get_json(force=True)
    waveform = data.get("waveform", "SINE").upper()
    channel  = int(data.get("channel", 1))
    reg  = 21 if channel == 1 else 22
    code = WAVEFORM_CODES.get(waveform, -1)
    body = f":w{reg}={code}."
    # Show exactly what bytes awg_send_cmd would transmit
    part1 = (body + "\r").encode("ascii")
    part2 = b"\n"
    return jsonify({
        "waveform": waveform,
        "code": code,
        "register": reg,
        "command_body": body,
        "bytes_part1_hex": part1.hex(),
        "bytes_part2_hex": part2.hex(),
        "bytes_part1_repr": repr(part1.decode("ascii")),
        "delay_between_ms": 150,
    })


@app.route("/api/scope/connect", methods=["POST"])
def connect_scope():
    data = request.get_json(force=True)
    resource = data.get("resource", "")
    if not resource:
        return jsonify({"ok": False, "message": "resource required"}), 400
    result = scope_connect(resource)
    return jsonify(result), (200 if result["ok"] else 500)


@app.route("/api/scope/disconnect", methods=["POST"])
def disconnect_scope():
    return jsonify(scope_disconnect())


@app.route("/api/scope/measure", methods=["GET", "POST"])
def measure_scope():
    if request.method == "POST":
        data = request.get_json(force=True) or {}
        channels = [int(c) for c in data.get("channels", [1, 2])]
        result = {"channels": channels}
        try:
            for ch in channels:
                vpp  = scope_measure_vpp(ch)
                freq = scope_measure_frequency(ch)
                vrms = vpp / (2 * math.sqrt(2))
                result[f"ch{ch}"] = {"vpp": round(vpp,6), "freq": round(freq,4), "vrms": round(vrms,6)}
            return jsonify(result)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    ref_ch = int(request.args.get("ref_ch", 1))
    dut_ch = int(request.args.get("dut_ch", 2))
    try:
        vpp_ref = scope_measure_vpp(ref_ch)
        vpp_dut = scope_measure_vpp(dut_ch)
        freq    = scope_measure_frequency(ref_ch)
        phase   = scope_measure_phase(ref_ch, dut_ch)
        gain_db = 20 * math.log10(vpp_dut / vpp_ref) if vpp_ref > 0 else None
        return jsonify({"ok": True, "freq_hz": freq, "vpp_ref": vpp_ref,
                        "vpp_dut": vpp_dut, "gain_db": gain_db, "phase_deg": phase})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/scope/raw", methods=["POST"])
def scope_raw():
    data = request.get_json(force=True)
    cmd   = data.get("command", data.get("cmd", ""))
    query = data.get("query", False)
    if not cmd:
        return jsonify({"ok": False, "error": "command required"}), 400
    try:
        if query:
            resp = scope_query(cmd)
            return jsonify({"ok": True, "response": resp})
        else:
            scope_write(cmd)
            return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# =============================================================================
# FLASK ROUTES  –  Bode sweep
# =============================================================================

def _launch_sweep(params):
    global sweep_running, sweep_thread
    if sweep_running:
        return {"ok": False, "error": "Sweep already running"}
    if awg_serial is None or not awg_serial.is_open:
        return {"ok": False, "error": "AWG not connected"}
    if scope_visa is None:
        return {"ok": False, "error": "Scope not connected"}
    sweep_running = True
    sweep_thread = threading.Thread(target=run_bode_sweep, args=(params,), daemon=True)
    sweep_thread.start()
    return {"ok": True}


@app.route("/api/bode/start", methods=["POST"])
def start_bode():
    return jsonify(_launch_sweep(request.get_json(force=True) or {}))


@app.route("/api/bode/sweep", methods=["POST"])
def sweep_bode():
    d = request.get_json(force=True) or {}
    params = {
        "freq_start":  d.get("f_start",  d.get("freq_start", 10)),
        "freq_stop":   d.get("f_stop",   d.get("freq_stop", 1e6)),
        "points":      d.get("points", 50),
        "amplitude":   d.get("amplitude", 1.0),
        "awg_channel": d.get("awg_channel", 1),
        "ref_channel": d.get("ref_channel", 1),
        "dut_channel": d.get("dut_channel", 2),
        "settle_ms":   d.get("settle_ms", 150),
        "auto_scale":  d.get("auto_scale", False),
    }
    return jsonify(_launch_sweep(params))


@app.route("/api/bode/stop", methods=["POST"])
def stop_bode():
    global sweep_running
    sweep_running = False
    return jsonify({"ok": True, "message": "Stop requested"})


@app.route("/api/bode/status", methods=["GET"])
def bode_status():
    return jsonify({
        "running": sweep_running,
        "points_collected": len(bode_results),
    })


@app.route("/api/bode/export_csv", methods=["GET"])
def export_csv():
    """Return the last sweep as a CSV file download."""
    import io
    from flask import Response

    if not bode_results:
        return jsonify({"ok": False, "message": "No sweep data available"}), 404

    si = io.StringIO()
    fieldnames = ["freq_hz", "vpp_ref", "vpp_dut", "gain_db", "phase_deg"]
    writer = csv.DictWriter(si, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(bode_results)
    output = si.getvalue()

    return Response(
        output,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=bode_sweep.csv"},
    )


@app.route("/api/bode/data", methods=["GET"])
def bode_data():
    """Return the accumulated sweep data as JSON."""
    return jsonify(bode_results)


# =============================================================================
# FLASK ROUTES  –  Instrument status
# =============================================================================

@app.route("/api/status", methods=["GET"])
def get_status():
    awg_ok   = awg_serial is not None and awg_serial.is_open
    scope_ok = scope_visa is not None
    return jsonify({
        "awg":   {"connected": awg_ok,   "port": getattr(awg_serial, "port", None) if awg_ok else None},
        "scope": {"connected": scope_ok, "resource": None},
        "sweep_running": sweep_running,
    })


# =============================================================================
# SCOPE RECORDING  (continuous multi-channel data capture)
# =============================================================================

def run_scope_recording(channels: list[int], interval_ms: int):
    """
    Background thread: polls the scope at `interval_ms` cadence,
    emits `scope_reading` events via Socket.IO, and appends rows to
    scope_record_data for CSV export.
    """
    global scope_record_running, scope_record_data
    scope_record_data = []
    seq = 0
    while scope_record_running:
        row = {"seq": seq, "time_s": round(time.time(), 4)}
        ok = True
        for ch in channels:
            try:
                vpp  = scope_measure_vpp(ch)
                freq = scope_measure_frequency(ch)
                row[f"vpp_ch{ch}"]  = round(vpp, 6)
                row[f"freq_ch{ch}"] = round(freq, 4)
            except Exception as e:
                row[f"vpp_ch{ch}"]  = None
                row[f"freq_ch{ch}"] = None
                ok = False
        scope_record_data.append(row)
        socketio.emit("scope_reading", row)
        seq += 1
        time.sleep(interval_ms / 1000.0)
    socketio.emit("scope_record_status", {"state": "stopped", "rows": len(scope_record_data)})


@app.route("/api/scope/record/start", methods=["POST"])
def scope_record_start():
    global scope_record_running, scope_record_thread
    if scope_record_running:
        return jsonify({"ok": False, "message": "Already recording"}), 409
    if scope_visa is None:
        return jsonify({"ok": False, "message": "Scope not connected"}), 400
    data = request.get_json(force=True) or {}
    channels     = [int(c) for c in data.get("channels", [1, 2])]
    interval_ms  = int(data.get("interval_ms", 500))
    scope_record_running = True
    scope_record_thread  = threading.Thread(
        target=run_scope_recording,
        args=(channels, interval_ms),
        daemon=True,
    )
    scope_record_thread.start()
    socketio.emit("scope_record_status", {"state": "running"})
    return jsonify({"ok": True, "message": "Recording started"})


@app.route("/api/scope/record/stop", methods=["POST"])
def scope_record_stop():
    global scope_record_running
    scope_record_running = False
    return jsonify({"ok": True, "message": "Stop requested", "rows": len(scope_record_data)})


@app.route("/api/scope/record/export_csv", methods=["GET"])
def scope_record_export_csv():
    """Download the captured scope recording as CSV."""
    import io
    from flask import Response
    if not scope_record_data:
        return jsonify({"ok": False, "message": "No recording data"}), 404
    si = io.StringIO()
    fieldnames = list(scope_record_data[0].keys())
    writer = csv.DictWriter(si, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(scope_record_data)
    return Response(
        si.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=scope_recording.csv"},
    )


@app.route("/api/scope/record/data", methods=["GET"])
def scope_record_get_data():
    return jsonify(scope_record_data)


# =============================================================================
# MAIN
# =============================================================================

if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, debug=True, use_reloader=False)
