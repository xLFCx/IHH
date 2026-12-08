"""Graceful stop for the mail poller (backlog G8).

A stop request (systemctl stop/restart sends SIGTERM) must not kill a packet that is
being read: by then its AI requests are spent, and the referral would be read, and
paid for, again on the next pass. So the first SIGTERM only sets a flag. The poller
finishes the message, retry or queued read it is on, checks the flag before starting
the next one, and exits 0. A second SIGTERM restores the default action, so an
operator can still force a stop. A pass cut short this way still writes the
intake.ok heartbeat for the messages it did finish; the process exits right after.

The systemd unit must allow for this: KillMode=mixed (the signal goes to the poller
only, not to an OCR process it is waiting on) and a TimeoutStopSec longer than the
slowest packet. See README, "Restarting the mail poller".
"""

import signal
import threading

_requested = threading.Event()


def requested() -> bool:
    return _requested.is_set()


def request(signum=None, frame=None) -> None:
    """Signal handler: the first call asks for a graceful stop; it also hands the
    signal back to its default action, so a second one stops at once."""
    _requested.set()
    if signum is not None:
        signal.signal(signum, signal.SIG_DFL)


def install() -> None:
    signal.signal(signal.SIGTERM, request)


def wait(seconds: float) -> bool:
    """Sleep up to `seconds`; True as soon as a stop is requested."""
    return _requested.wait(seconds)


def reset() -> None:
    """For tests: forget an earlier request."""
    _requested.clear()
