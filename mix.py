#!/usr/bin/env python3
"""Play a song on the JBL speaker and mix AudioBox input 1 on top.

Runs on the Pi. PipeWire does the mixing: the song and the live input are two
streams sent to the same output. Devices are found by name, so it does not
matter which USB port they are plugged into.

Effects apply to the live input only, never the song, in this order:
distortion, chorus, flanger, delay, reverb. Each effect flag takes an optional
profile, written as --reverb=hall.

Recording: --record NAME with --bars N or --seconds S records the live input
(with its effects, without the song) after a count-in of clicks, and saves it
as recordings/NAME.wav next to this script. --loop NAME then plays that
recording on repeat under the live input; it can be given more than once.

Every numeric option can also be set through the environment variable named
in its help text (for example OUT_VOL=0.65). Stop with Ctrl-C.

Chorus, flanger, distortion and reverb need the Debian packages swh-plugins
and tap-plugins (LADSPA plugins in /usr/lib/ladspa).
"""

import argparse
import array
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave

NAME = "pi5-guitar"
LADSPA_DIR = "/usr/lib/ladspa/"
DEFAULT_SONG = os.path.expanduser("~/pi5-proto/dreaming-in-432hz.mp3")
RECORDINGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
RATE = 48000  # sample rate of recordings and of the PipeWire graph

# Distortion: (plugin file, plugin label, plugin controls, default drive).
DISTORTION = {
    "overdrive": ("tap_tubewarmth", "tap_tubewarmth", {"Drive": 5, "Tape--Tube Blend": 10}, 8),
    "crunch": ("valve_1209", "valve", {"Distortion level": 0.7, "Distortion character": 0.4}, 16),
    "fuzz": ("valve_1209", "valve", {"Distortion level": 0.9, "Distortion character": 0.9}, 50),
}

# Chorus: controls of the tap_chorusflanger plugin.
CHORUS = {
    "subtle": {"Frequency [Hz]": 0.5, "Depth [%]": 30, "Delay [ms]": 20, "Dry Level [dB]": 0, "Wet Level [dB]": -6},
    "classic": {"Frequency [Hz]": 1.0, "Depth [%]": 50, "Delay [ms]": 25, "Dry Level [dB]": 0, "Wet Level [dB]": -3},
    "lush": {"Frequency [Hz]": 1.6, "Depth [%]": 80, "Delay [ms]": 30, "Dry Level [dB]": 0, "Wet Level [dB]": 0},
}

# Flanger: controls of the swh flanger plugin.
FLANGER = {
    "subtle": {"Delay base (ms)": 3.0, "Max slowdown (ms)": 1.5, "LFO frequency (Hz)": 0.5, "Feedback": 0.2},
    "classic": {"Delay base (ms)": 2.0, "Max slowdown (ms)": 3.0, "LFO frequency (Hz)": 0.3, "Feedback": 0.5},
    "jet": {"Delay base (ms)": 1.0, "Max slowdown (ms)": 6.0, "LFO frequency (Hz)": 0.15, "Feedback": 0.85},
}

# Delay: (ms between echoes, level of each echo relative to the one before,
# number of echoes).
DELAY = {
    "double": (35, 0.8, 1),
    "slapback": (110, 0.6, 1),
    "echo": (350, 0.5, 4),
    "dotted": (375, 0.55, 5),
    "long": (500, 0.6, 6),
    "ambient": (650, 0.7, 7),
}


def _gverb(size, seconds, damping, dry_db, early_db, tail_db):
    return ("gverb_1216", "gverb", {
        "Roomsize (m)": size, "Reverb time (s)": seconds, "Damping": damping,
        "Input bandwidth": 0.75, "Dry signal level (dB)": dry_db,
        "Early reflection level (dB)": early_db, "Tail level (dB)": tail_db,
    }, "Input", "Left output")


# Reverb: (plugin file, plugin label, plugin controls, input port, output port).
# Plate uses TAP Reverb's "Plate (Medium)" type; the swh plate plugin produced
# no reverb tail at all in testing on the Pi.
REVERB = {
    "room": _gverb(12, 0.8, 0.6, -1, -14, -20),
    "hall": _gverb(60, 3.0, 0.4, -1, -16, -17),
    "plate": ("tap_reverb", "tap_reverb", {
        "Decay [ms]": 2000, "Dry Level [dB]": 0, "Wet Level [dB]": -8, "Comb Filters": 1,
        "Allpass Filters": 1, "Bandpass Filter": 1, "Enhanced Stereo": 0, "Reverb Type": 18,
    }, "Input Left", "Output Left"),
    "cathedral": _gverb(150, 8.0, 0.3, -2, -20, -15),
}


def die(message):
    sys.exit("mix.py: " + message)


def ranged(lo, hi, whole=False):
    """argparse type: a number within [lo, hi]."""
    def parse(text):
        try:
            value = int(text) if whole else float(text)
        except ValueError:
            raise argparse.ArgumentTypeError("'%s' is not a %snumber" % (text, "whole " if whole else ""))
        if not lo <= value <= hi:
            raise argparse.ArgumentTypeError("'%s' is not between %s and %s" % (text, lo, hi))
        return value
    return parse


def time_signature(text):
    """argparse type: "4/4" -> (beats per bar, beat unit)."""
    try:
        beats, unit = (int(part) for part in text.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError("'%s' is not a time signature like 4/4" % text)
    if not 1 <= beats <= 16 or unit not in (2, 4, 8, 16):
        raise argparse.ArgumentTypeError("'%s' is not a supported time signature" % text)
    return beats, unit


def recording_path(name):
    """Path of a recording by name; the name must not contain a directory."""
    if os.path.basename(name) != name or name in ("", ".", ".."):
        raise SystemExit("mix.py: a recording name must be a plain file name, not a path: '%s'" % name)
    return os.path.join(RECORDINGS_DIR, name if name.lower().endswith(".wav") else name + ".wav")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    env = os.environ.get

    def number(flag, var, default, lo, hi, text, whole=False):
        # The environment value goes through the same range check as a flag.
        raw = env(var)
        parser.add_argument(flag, type=ranged(lo, hi, whole), metavar="N",
                            default=raw if raw not in (None, "") else default,
                            help="%s, %s-%s (env %s, default %s)" % (text, lo, hi, var, default))

    def effect(flag, table, default):
        parser.add_argument(flag, nargs="?", const=default, choices=list(table), metavar="PROFILE",
                            help="%s (default %s)" % (" | ".join(table), default))

    parser.add_argument("--song", default=DEFAULT_SONG, metavar="FILE", help="song to play (default %(default)s)")
    parser.add_argument("--no-song", action="store_true", help="live input only, no song")
    parser.add_argument("--song-once", action="store_true",
                        help="play the song once instead of repeating it")
    parser.add_argument("--record", metavar="NAME",
                        help="record the live input to recordings/NAME.wav, then exit; needs --bars or --seconds")
    parser.add_argument("--bars", type=ranged(0.25, 256), metavar="N", help="length of the recording in bars")
    parser.add_argument("--seconds", type=ranged(0.5, 1800), metavar="S", help="length of the recording in seconds")
    parser.add_argument("--count-in", type=ranged(0, 64, whole=True), metavar="N",
                        help="clicks before the recording starts (default one bar; 0 for none)")
    parser.add_argument("--time-sig", type=time_signature, default=(4, 4), metavar="B/U",
                        help="time signature for the count-in and --bars (default 4/4)")
    parser.add_argument("--overwrite", action="store_true", help="allow --record to replace an existing recording")
    parser.add_argument("--loop", action="append", default=[], metavar="NAME",
                        help="play recordings/NAME.wav on repeat; may be given more than once")
    effect("--distortion", DISTORTION, "overdrive")
    effect("--chorus", CHORUS, "classic")
    effect("--flanger", FLANGER, "classic")
    effect("--delay", DELAY, "echo")
    effect("--reverb", REVERB, "hall")
    number("--out-vol", "OUT_VOL", 0.7, 0, 1.0, "speaker volume; sets the JBL's own USB volume")
    number("--song-vol", "SONG_VOL", 0.8, 0, 1.0, "song level within the mix")
    number("--in-vol", "IN_VOL", 1.0, 0, 4.0, "live input level within the mix")
    number("--latency-ms", "LATENCY_MS", 5, 1, 100, "requested buffer for the live input in ms")
    number("--bpm", "BPM", 100, 30, 300, "tempo for the count-in and --bars")
    number("--loop-vol", "LOOP_VOL", 1.0, 0, 1.0, "level of the loops within the mix")
    number("--click-vol", "CLICK_VOL", 0.8, 0.05, 1.0, "level of the count-in clicks")
    number("--dist-drive", "DIST_DRIVE", None, 1, 200, "how hard the distortion is driven; overrides the profile")
    number("--dist-level", "DIST_LEVEL", 0.04, 0, 1.0, "output level of the distortion")
    number("--delay-ms", "DELAY_MS", None, 20, 1500, "time between echoes in ms; overrides the profile", whole=True)
    number("--delay-level", "DELAY_LEVEL", None, 0, 0.9, "each echo relative to the one before; overrides the profile")
    number("--delay-repeats", "DELAY_REPEATS", None, 1, 7, "number of echoes; overrides the profile", whole=True)
    parser.add_argument("--out-match", default=env("OUT_MATCH", "JBL"), metavar="TEXT",
                        help="text that identifies the speaker (env OUT_MATCH, default JBL)")
    parser.add_argument("--in-match", default=env("IN_MATCH", "AudioBox"), metavar="TEXT",
                        help="text that identifies the interface (env IN_MATCH, default AudioBox)")
    args = parser.parse_args()

    if args.record:
        if (args.bars is None) == (args.seconds is None):
            parser.error("--record needs exactly one of --bars or --seconds")
        args.record_path = recording_path(args.record)
        if os.path.exists(args.record_path) and not args.overwrite:
            parser.error("%s already exists; pick another name or add --overwrite" % args.record_path)
    elif args.bars is not None or args.seconds is not None or args.count_in is not None or args.overwrite:
        parser.error("--bars, --seconds, --count-in and --overwrite only apply with --record")
    if args.count_in is None:
        args.count_in = args.time_sig[0]

    args.loop_paths = [recording_path(name) for name in args.loop]
    for path in args.loop_paths:
        if not os.path.isfile(path):
            have = sorted(f[:-4] for f in os.listdir(RECORDINGS_DIR) if f.endswith(".wav")) if os.path.isdir(RECORDINGS_DIR) else []
            parser.error("no recording %s (available: %s)" % (path, ", ".join(have) or "none yet"))
    return args


def pipewire_nodes():
    """Properties and id of every PipeWire object that has properties."""
    dump = subprocess.run(["pw-dump"], capture_output=True, check=True).stdout
    for obj in json.loads(dump):
        props = (obj.get("info") or {}).get("props") or {}
        if props:
            yield obj["id"], props


def find_node(media_class, text):
    """node.name of the first node of this class whose description contains text."""
    for _, props in pipewire_nodes():
        if props.get("media.class") == media_class and text.lower() in props.get("node.description", "").lower():
            return props["node.name"]
    return None


def node_id(node_name):
    for ident, props in pipewire_nodes():
        if props.get("node.name") == node_name:
            return ident
    return None


def build_effects(args, source, sink):
    """Return (filter-chain config text, one-line summary), or (None, None).

    The graph is mono: interface channel 1 goes through the selected effects
    in order and the result is sent to both speaker channels.
    """
    nodes, links, stages, summary = [], [], [], []

    def quoted(text):
        return '"%s"' % text

    def controls(values):
        return "{ " + " ".join("%s = %s" % (quoted(k), v) for k, v in values.items()) + " }"

    def builtin(name, label, control=None, config=None):
        node = "{ type = builtin label = %s name = %s" % (label, name)
        if config:
            node += " config = " + controls(config)
        if control:
            node += " control = " + controls(control)
        nodes.append(node + " }")

    def ladspa(name, lib, label, control):
        path = LADSPA_DIR + lib + ".so"
        if not os.path.exists(path):
            die("effect plugin missing: %s (install swh-plugins and tap-plugins)" % path)
        nodes.append("{ type = ladspa name = %s plugin = %s label = %s control = %s }"
                     % (name, quoted(path), label, controls(control)))

    def link(output, inp):
        links.append("{ output = %s input = %s }" % (quoted(output), quoted(inp)))

    if args.distortion:
        # The plugins only distort a signal near full scale, and a guitar
        # straight into the interface is far below that, hence the drive
        # stage. The limit stage caps what reaches the plugin: the valve
        # plugin goes permanently silent if fed a signal several times full
        # scale. The level stage brings the (now much louder) result back
        # down near the clean level.
        lib, label, ctl, drive = DISTORTION[args.distortion]
        drive = args.dist_drive if args.dist_drive is not None else drive
        builtin("dist_drive", "linear", {"Mult": drive, "Add": 0})
        builtin("dist_limit", "clamp", {"Min": -1.5, "Max": 1.5})
        ladspa("dist", lib, label, ctl)
        builtin("dist_level", "linear", {"Mult": args.dist_level, "Add": 0})
        link("dist_drive:Out", "dist_limit:In")
        link("dist_limit:Out", "dist:Input")
        link("dist:Output", "dist_level:In")
        stages.append(("dist_drive:In", "dist_level:Out"))
        summary.append("distortion=%s (drive %g, level %g)" % (args.distortion, drive, args.dist_level))

    if args.chorus:
        ladspa("chorus", "tap_chorusflanger", "tap_chorusflanger", CHORUS[args.chorus])
        stages.append(("chorus:Input_L", "chorus:Output_L"))
        summary.append("chorus=" + args.chorus)

    if args.flanger:
        ladspa("flanger", "flanger_1191", "flanger", FLANGER[args.flanger])
        stages.append(("flanger:Input", "flanger:Output"))
        summary.append("flanger=" + args.flanger)

    if args.delay:
        # PipeWire's built-in delay has no feedback, so the echo is built
        # from separate delays, each quieter than the last, mixed with the
        # dry signal.
        ms, level, repeats = DELAY[args.delay]
        ms = args.delay_ms if args.delay_ms is not None else ms
        level = args.delay_level if args.delay_level is not None else level
        repeats = args.delay_repeats if args.delay_repeats is not None else repeats
        builtin("delay_dry", "copy")
        gains = {"Gain 1": 1.0}
        link("delay_dry:Out", "delay_mix:In 1")
        for i in range(1, repeats + 1):
            seconds = i * ms / 1000.0
            builtin("delay_%d" % i, "delay", {"Delay (s)": "%.3f" % seconds}, {"max-delay": "%.3f" % (seconds + 0.1)})
            gains["Gain %d" % (i + 1)] = "%.4f" % (level ** i)
            link("delay_dry:Out", "delay_%d:In" % i)
            link("delay_%d:Out" % i, "delay_mix:In %d" % (i + 1))
        builtin("delay_mix", "mixer", gains)
        stages.append(("delay_dry:In", "delay_mix:Out"))
        summary.append("delay=%s (%d ms, %d repeats, each at %g)" % (args.delay, ms, repeats, level))

    if args.reverb:
        lib, label, ctl, inp, output = REVERB[args.reverb]
        ladspa("reverb", lib, label, ctl)
        stages.append(("reverb:" + inp, "reverb:" + output))
        summary.append("reverb=" + args.reverb)

    if not stages:
        return None, None
    for (_, output), (inp, _) in zip(stages, stages[1:]):
        link(output, inp)

    quantum = max(32, round(args.latency_ms * 48))
    indent = " " * 10
    conf = """context.properties = { log.level = 0 }
context.spa-libs = {
  audio.convert.* = audioconvert/libspa-audioconvert
  support.*       = support/libspa-support
}
context.modules = [
  { name = libpipewire-module-rt flags = [ ifexists nofail ] }
  { name = libpipewire-module-protocol-native }
  { name = libpipewire-module-client-node }
  { name = libpipewire-module-adapter }
  { name = libpipewire-module-filter-chain
    args = {
      node.description = "%(name)s effects"
      filter.graph = {
        nodes = [
%(nodes)s
        ]
        links = [
%(links)s
        ]
        inputs  = [ "%(first)s" ]
        outputs = [ "%(last)s" ]
      }
      capture.props = {
        node.name = "input.%(name)s"
        audio.position = [ FL ]
        stream.dont-remix = true
        target.object = "%(source)s"
        node.latency = %(quantum)d/48000
      }
      playback.props = {
        node.name = "output.%(name)s"
        audio.position = [ MONO ]
        target.object = "%(sink)s"
        node.latency = %(quantum)d/48000
      }
    }
  }
]
""" % {
        "name": NAME, "source": source, "sink": sink, "quantum": quantum,
        "nodes": "\n".join(indent + n for n in nodes),
        "links": "\n".join(indent + l for l in links),
        "first": stages[0][0], "last": stages[-1][1],
    }
    return conf, ", ".join(summary)


def first_port(node_name, direction, timeout=3.0):
    """Wait for a node's first port ("-o" outputs or "-i" inputs) and return it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ports = subprocess.run(["pw-link", direction], capture_output=True, text=True).stdout.split("\n")
        for port in ports:
            if port.startswith(node_name + ":") and ":monitor_" not in port:
                return port
        time.sleep(0.05)
    die("PipeWire port of %s did not appear" % node_name)


def write_count_in(path, clicks, beat_frames, beats_per_bar, lead_frames):
    """Write a click track: silence, then one click per beat, accented on bar starts."""
    samples = array.array("h", bytes(2 * (lead_frames + clicks * beat_frames)))
    length = int(0.025 * RATE)
    for k in range(clicks):
        freq = 1600 if k % beats_per_bar == 0 else 1000
        start = lead_frames + k * beat_frames
        for i in range(length):
            samples[start + i] = int(0.6 * 32767 * math.exp(-i / (0.006 * RATE)) * math.sin(2 * math.pi * freq * i / RATE))
    with wave.open(path, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(samples.tobytes())


def record_take(args, sink, spawn):
    """Count in, record the live input for the requested length, save it.

    The recorder captures two channels: the live input stream (after effects
    and its volume) and the click track. Both pass through the same PipeWire
    graph, so the position of the first click in the file gives the exact
    sample where the take starts, however long the processes took to start.
    """
    beats_per_bar, unit = args.time_sig
    beat_frames = round(RATE * 60.0 / args.bpm * 4 / unit)
    if args.bars is not None:
        take_frames = round(args.bars * beats_per_bar * beat_frames)
    else:
        take_frames = round(args.seconds * RATE)
    take_seconds = take_frames / RATE
    lead_frames = RATE  # silence before the first click, to get everything linked

    workdir = tempfile.mkdtemp(prefix="pi5-rec-")
    try:
        raw_path = os.path.join(workdir, "raw.wav")
        recorder = spawn(["pw-record", "--target", "0", "-P", "node.name=pi5-rec", "--rate", str(RATE),
                          "--channels", "2", "--format", "s32", raw_path])
        first_port("pi5-rec", "-i")
        subprocess.run(["pw-link", first_port("output." + NAME, "-o"), "pi5-rec:input_FL"], check=True)

        if args.count_in:
            click_path = os.path.join(workdir, "click.wav")
            write_count_in(click_path, args.count_in, beat_frames, beats_per_bar, lead_frames)
            click = spawn(["pw-play", "--target", sink, "-P", "node.name=pi5-click",
                           "--volume", str(args.click_vol), click_path])
            subprocess.run(["pw-link", first_port("pi5-click", "-o"), "pi5-rec:input_FR"], check=True)
            print("count-in: %d clicks at %g bpm ..." % (args.count_in, args.bpm), flush=True)
            click.wait()
        print("RECORDING %.1f s ..." % take_seconds, flush=True)
        time.sleep(take_seconds + 0.8)  # margin for the delay through the graph
        recorder.terminate()
        recorder.wait()

        with wave.open(raw_path) as raw:
            frames = array.array("i")
            frames.frombytes(raw.readframes(raw.getnframes()))
        guitar, clicks = frames[0::2], frames[1::2]

        start = 0
        if args.count_in:
            peak = max(max(clicks), -min(clicks)) if clicks else 0
            if peak < 2 ** 31 * 0.001:
                die("the count-in clicks were not captured, so the take could not be lined up; nothing saved")
            threshold = peak * 0.2
            first = next(i for i, v in enumerate(clicks) if abs(v) > threshold)
            # The last click must be where the tempo says, or the first one was missed.
            last = first + (args.count_in - 1) * beat_frames
            if not any(abs(v) > threshold for v in clicks[last:last + RATE // 100]):
                die("the count-in clicks were not all captured, so the take could not be lined up; nothing saved")
            start = first + args.count_in * beat_frames
        take = guitar[start:start + take_frames]
        if len(take) < take_frames:
            die("the recording ended %.2f s early; nothing saved" % ((take_frames - len(take)) / RATE))

        # A few milliseconds of fade at each end so a loop does not click at the seam.
        fade = min(int(0.003 * RATE), take_frames // 2)
        for i in range(fade):
            take[i] = take[i] * i // fade
            take[-1 - i] = take[-1 - i] * i // fade

        os.makedirs(RECORDINGS_DIR, exist_ok=True)
        partial = args.record_path + ".part"
        with wave.open(partial, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(4)
            out.setframerate(RATE)
            out.writeframes(take.tobytes())
        os.replace(partial, args.record_path)

        peak = max(max(take), -min(take)) / 2 ** 31
        level = "%.1f dB" % (20 * math.log10(peak)) if peak > 0 else "silent"
        print("saved %s (%.2f s, peak %s)" % (args.record_path, take_seconds, level))
        if peak < 0.003:
            print("warning: the take is nearly silent; check the input gain and that the guitar is plugged into input 1")
        elif peak > 0.99:
            print("warning: the take reached full scale and may be clipped; lower --in-vol or the input gain")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def start_loop(path, sink, volume, spawn):
    """Play a recording on repeat with no gap, by feeding it to pw-play as raw audio."""
    with wave.open(path) as loop:
        channels, width, rate, count = loop.getnchannels(), loop.getsampwidth(), loop.getframerate(), loop.getnframes()
        data = loop.readframes(count)
    fmt = {2: "s16", 4: "s32"}.get(width)
    if not fmt or not data:
        die("cannot loop %s: need a non-empty 16-bit or 32-bit WAV" % path)
    player = spawn(["pw-play", "--target", sink, "--raw", "--rate", str(rate), "--channels", str(channels),
                    "--format", fmt, "--volume", str(volume), "-"], stdin=subprocess.PIPE, bufsize=0)

    def feed():
        # Unbuffered pipe: nothing is left to flush when the player is stopped.
        view = memoryview(data)
        try:
            while True:
                sent = 0
                while sent < len(view):
                    sent += player.stdin.write(view[sent:])
        except (BrokenPipeError, OSError, ValueError):
            pass
    threading.Thread(target=feed, daemon=True).start()
    return count / rate


def main():
    args = parse_args()
    if not args.no_song and not os.path.isfile(args.song):
        die("song not found: " + args.song)

    sink = find_node("Audio/Sink", args.out_match)
    source = find_node("Audio/Source", args.in_match)
    if not sink:
        die("no '%s' speaker found. For the JBL Flip 7: plug the cable into the Pi first, "
            "hold Play on the speaker, then plug the cable into the speaker." % args.out_match)
    if not source:
        die("no '%s' input found. Is the interface plugged in?" % args.in_match)

    conf_text, summary = build_effects(args, source, sink)

    # Turn a kill (for example from `timeout`) into the same path as Ctrl-C.
    def on_term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)

    children = []
    conf_path = None

    def spawn(command, **kwargs):
        child = subprocess.Popen(command, **kwargs)
        children.append(child)
        return child

    try:
        # Speaker volume. The Pi starts new outputs at 40%, which is very
        # quiet on the JBL.
        subprocess.run(["wpctl", "set-volume", str(node_id(sink)), str(args.out_vol)], check=True)

        # Live input: channel 1 (FL) of the interface only, to both speaker channels.
        if conf_text:
            with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as handle:
                handle.write(conf_text)
                conf_path = handle.name
            live = spawn(["pipewire", "-c", conf_path])
        else:
            live = spawn([
                "pw-loopback", "-n", NAME, "-c", "1", "-m", "[ MONO ]", "-l", str(args.latency_ms),
                "-C", source, "-P", sink,
                "--capture-props=audio.position=[ FL ] stream.dont-remix=true",
            ])

        # Apply the live input volume once the stream exists.
        for _ in range(15):
            if live.poll() is not None:
                die("the live input stream failed to start")
            ident = node_id("output." + NAME)
            if ident is not None:
                subprocess.run(["wpctl", "set-volume", str(ident), str(args.in_vol)], check=True)
                break
            time.sleep(0.2)
        else:
            die("the live input stream did not start")

        loops = ["%s (%.2f s)" % (name, start_loop(path, sink, args.loop_vol, spawn))
                 for name, path in zip(args.loop, args.loop_paths)]

        print("effects: " + (summary or "none"))
        print("input : %s (channel 1), volume %g, buffer %g ms" % (source, args.in_vol, args.latency_ms))
        print("output: %s, speaker volume %g" % (sink, args.out_vol))
        print("song  : off" if args.no_song else "song  : %s, volume %g" % (args.song, args.song_vol))
        if loops:
            print("loops : %s, volume %g" % (", ".join(loops), args.loop_vol))
        print("Ctrl-C to stop.", flush=True)

        if args.record:
            if not args.no_song:
                spawn(["pw-play", "--target", sink, "--volume", str(args.song_vol), args.song])
            record_take(args, sink, spawn)
            return

        if args.no_song:
            if live.wait() != 0:
                die("the live input stream stopped unexpectedly")
            return

        while True:
            song = spawn(["pw-play", "--target", sink, "--volume", str(args.song_vol), args.song])
            if song.wait() != 0:
                die("song playback failed")
            children.remove(song)
            if args.song_once:
                return
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
        if conf_path:
            os.unlink(conf_path)
        print("stopped.")

if __name__ == "__main__":
    main()
