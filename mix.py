#!/usr/bin/env python3
"""Play a song on the JBL speaker and mix AudioBox input 1 on top.

Runs on the Pi. PipeWire does the mixing: the song and the live input are two
streams sent to the same output. Devices are found by name, so it does not
matter which USB port they are plugged into.

Effects apply to the live input only, never the song, in this order:
distortion, chorus, flanger, delay, reverb. Each effect flag takes an optional
profile, written as --reverb=hall.

Every numeric option can also be set through the environment variable named
in its help text (for example OUT_VOL=0.65). Stop with Ctrl-C.

Chorus, flanger, distortion and reverb need the Debian packages swh-plugins
and tap-plugins (LADSPA plugins in /usr/lib/ladspa).
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

NAME = "pi5-guitar"
LADSPA_DIR = "/usr/lib/ladspa/"
DEFAULT_SONG = os.path.expanduser("~/pi5-proto/dreaming-in-432hz.mp3")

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
    parser.add_argument("--no-loop", action="store_true", default=env("LOOP") == "0",
                        help="play the song once instead of repeating it (env LOOP=0)")
    effect("--distortion", DISTORTION, "overdrive")
    effect("--chorus", CHORUS, "classic")
    effect("--flanger", FLANGER, "classic")
    effect("--delay", DELAY, "echo")
    effect("--reverb", REVERB, "hall")
    number("--out-vol", "OUT_VOL", 0.7, 0, 1.0, "speaker volume; sets the JBL's own USB volume")
    number("--song-vol", "SONG_VOL", 0.8, 0, 1.0, "song level within the mix")
    number("--in-vol", "IN_VOL", 1.0, 0, 4.0, "live input level within the mix")
    number("--latency-ms", "LATENCY_MS", 5, 1, 100, "requested buffer for the live input in ms")
    number("--dist-drive", "DIST_DRIVE", None, 1, 200, "how hard the distortion is driven; overrides the profile")
    number("--dist-level", "DIST_LEVEL", 0.04, 0, 1.0, "output level of the distortion")
    number("--delay-ms", "DELAY_MS", None, 20, 1500, "time between echoes in ms; overrides the profile", whole=True)
    number("--delay-level", "DELAY_LEVEL", None, 0, 0.9, "each echo relative to the one before; overrides the profile")
    number("--delay-repeats", "DELAY_REPEATS", None, 1, 7, "number of echoes; overrides the profile", whole=True)
    parser.add_argument("--out-match", default=env("OUT_MATCH", "JBL"), metavar="TEXT",
                        help="text that identifies the speaker (env OUT_MATCH, default JBL)")
    parser.add_argument("--in-match", default=env("IN_MATCH", "AudioBox"), metavar="TEXT",
                        help="text that identifies the interface (env IN_MATCH, default AudioBox)")
    return parser.parse_args()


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

    live = song = conf_path = None
    try:
        # Speaker volume. The Pi starts new outputs at 40%, which is very
        # quiet on the JBL.
        subprocess.run(["wpctl", "set-volume", str(node_id(sink)), str(args.out_vol)], check=True)

        # Live input: channel 1 (FL) of the interface only, to both speaker channels.
        if conf_text:
            with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as handle:
                handle.write(conf_text)
                conf_path = handle.name
            live = subprocess.Popen(["pipewire", "-c", conf_path])
        else:
            live = subprocess.Popen([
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

        print("effects: " + (summary or "none"))
        print("input : %s (channel 1), volume %g, buffer %g ms" % (source, args.in_vol, args.latency_ms))
        print("output: %s, speaker volume %g" % (sink, args.out_vol))
        print("song  : off" if args.no_song else "song  : %s, volume %g" % (args.song, args.song_vol))
        print("Ctrl-C to stop.", flush=True)

        if args.no_song:
            if live.wait() != 0:
                die("the live input stream stopped unexpectedly")
            return

        while True:
            song = subprocess.Popen(["pw-play", "--target", sink, "--volume", str(args.song_vol), args.song])
            if song.wait() != 0:
                die("song playback failed")
            if args.no_loop:
                return
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for proc in (song, live):
            if proc and proc.poll() is None:
                proc.terminate()
        for proc in (song, live):
            if proc:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if conf_path:
            os.unlink(conf_path)
        print("stopped.")


if __name__ == "__main__":
    main()
