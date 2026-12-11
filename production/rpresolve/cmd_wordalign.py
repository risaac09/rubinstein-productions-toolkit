"""
wordalign: Whisper word times re-timed by forced alignment (whisperX's
wav2vec2 aligner) against the source audio; wordsnap when whisperx is not
installed. Offline; the work is rpresolve/wordalign.py.
"""

from rpresolve import cli

NAME = "wordalign"
HELP = "Offline: re-time Whisper word times by forced alignment (whisperX), else wordsnap"


def add_arguments(p):
    from rpresolve import wordalign  # stdlib at import; numpy and whisperx load in run()
    wordalign.add_arguments(p)


def run(args):
    from rpresolve import wordalign
    return wordalign.run(args)


if __name__ == "__main__":
    cli.script(__name__)
