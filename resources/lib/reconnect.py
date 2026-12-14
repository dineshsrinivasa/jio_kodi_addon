# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import threading
import time
from urllib.parse import urlencode
from uuid import uuid4

import xbmc
import xbmcgui
from codequick import Script

# Minimal auto-reconnect: no settings, no stall polling.
# If playback ENDS/ERRORS on its own (expired __hdnea__ token, dead stream,
# buffer failure), re-resolve a FRESH stream URL and restart playback.
# A user-initiated stop (onPlayBackStopped: Stop button, channel switch)
# never triggers a reconnect.
MAX_ATTEMPTS = 3
START_TIMEOUT = 35  # seconds to wait for playback to begin
RESTART_TIMEOUT = 10  # seconds to wait for a restart to begin playing
REFRESH_BACKOFF = 3  # seconds before retrying when resolving a fresh URL fails
MIN_RUN_SECONDS = 10  # healthy playback this long resets the failure budget

# Cross-invocation marker: only the newest watcher may reconnect. PVR channel
# zaps do NOT fire onPlayBackStopped (verified in kodi.log), so without this
# every watcher ever spawned stays alive and they all race to restart the
# player when a stream dies. Stored on the Home window so it survives plugin
# route re-imports.
TOKEN_PROP = "JioTV.reconnect.token"


class PlayerWatcher(xbmc.Player):
    """Flags playback endings; distinguishes stream failure from user stop."""

    def __init__(self):
        xbmc.Player.__init__(self)
        self.stopped = False
        self.failed = False
        self._restarting = False

    def _ignored(self):
        # Events fired while we ourselves restart playback are not failures.
        return self._restarting

    def onPlayBackStopped(self):
        if self._ignored():
            return
        Script.log("RECONNECT: playback stopped by user", lvl=Script.DEBUG)
        self.stopped = True

    def onPlayBackEnded(self):
        if self._ignored():
            return
        Script.log("RECONNECT: playback ended (stream failure)", lvl=Script.WARNING)
        self.failed = True

    def onPlayBackError(self):
        if self._ignored():
            return
        Script.log("RECONNECT: playback error (stream failure)", lvl=Script.WARNING)
        self.failed = True


def _make_listitem(info):
    """Build a ListItem for restarting playback outside codequick."""
    item = xbmcgui.ListItem(path=info.get("url", ""))
    item.setProperty("IsPlayable", "true")
    item.setProperty("inputstream", "inputstream.adaptive")
    item.setProperty(
        "inputstream.adaptive.manifest_type", "mpd" if info.get("isMpd") else "hls"
    )
    if info.get("mode") == "direct":
        dh = info.get("direct_headers")
        if dh:
            enc = urlencode(dh)
            item.setProperty("inputstream.adaptive.stream_headers", enc)
            item.setProperty("inputstream.adaptive.manifest_headers", enc)
        item.setMimeType("application/vnd.apple.mpegurl")
    else:
        item.setProperty(
            "inputstream.adaptive.stream_selection_type",
            info.get("select_type", "adaptive"),
        )
        item.setProperty("inputstream.adaptive.chooser_resolution_secure_max", "4k")
        if info.get("headers"):
            enc = urlencode(info["headers"])
            item.setProperty("inputstream.adaptive.stream_headers", enc)
            item.setProperty("inputstream.adaptive.manifest_headers", enc)
        # license_key must be set even for plain HLS: inputstream.adaptive
        # downloads AES-128 #EXT-X-KEY URIs using the license_key header
        # block (HLSTree::OnDataArrived -> DownloadKey(license.reqHeaders)),
        # and Jio's key server rejects the request without the session
        # headers (HTTP 403 -> "Codec id 27 require extradata" -> playback
        # dies seconds after a restart). The first play sets these;
        # mirror it exactly.
        if info.get("license_key"):
            item.setProperty("inputstream.adaptive.license_type", "drm")
            item.setProperty("inputstream.adaptive.license_key", info["license_key"])
    item.setContentLookup(False)
    return item


def watchdog(channel_id, refresh, token, max_attempts=MAX_ATTEMPTS):
    """Monitor one playback session and reconnect it with a fresh URL.

    `refresh()` must re-resolve the stream (returning a new info dict with a
    freshly signed URL); replaying a cached URL would just 403, because Jio
    media tokens live only ~2 minutes.

    `token` identifies this playback session: when a newer session takes
    over (channel switch), the property no longer matches and this watcher
    exits instead of fighting over the player.

    Runs in its own (non-daemon) thread so it survives the plugin route
    returning; exits on user stop, Kodi shutdown, or when attempts run out.
    """
    watch = PlayerWatcher()
    mon = xbmc.Monitor()
    win = xbmcgui.Window(10000)

    def superseded():
        if token is None:
            return False
        try:
            return win.getProperty(TOKEN_PROP) != token
        except Exception:
            return False

    # Wait for the initial playback to start (or fail).
    start_wait = time.time()
    while (
        not watch.isPlaying()
        and not watch.stopped
        and not watch.failed
        and not superseded()
        and not mon.abortRequested()
    ):
        if time.time() - start_wait > START_TIMEOUT:
            Script.log(
                "RECONNECT: playback never started within %ds; exiting"
                % START_TIMEOUT,
                lvl=Script.DEBUG,
            )
            return
        xbmc.sleep(500)

    if watch.stopped or superseded() or mon.abortRequested():
        return

    Script.log(
        "RECONNECT: monitoring playback for channel %s (max %d attempts)"
        % (channel_id, max_attempts),
        lvl=Script.INFO,
    )

    attempt = 0
    dead = False  # playback is down and must be re-resolved
    playing_since = None  # when the current healthy run started
    while not watch.stopped and not mon.abortRequested() and not superseded():
        if watch.isPlaying():
            if playing_since is None:
                playing_since = time.time()
            dead = False
            watch.failed = False
            xbmc.sleep(500)
            continue

        if not dead and not watch.failed:
            # Not playing yet, but no failure signalled either (e.g. the
            # brief gap right after a restart) - keep waiting.
            xbmc.sleep(500)
            continue

        # Playback died on its own -> reconnect with a FRESH stream URL.
        ran = (time.time() - playing_since) if playing_since else 0
        playing_since = None
        if ran >= MIN_RUN_SECONDS:
            # Healthy run: the stream token simply expired (~2 min on Jio).
            # That is expected, so it must not burn the retry budget -
            # otherwise every channel dies after ~3 token renewals.
            attempt = 0
        dead = False
        watch.failed = False
        attempt += 1
        if attempt > max_attempts:
            Script.log(
                "RECONNECT: giving up on channel %s after %d attempts"
                % (channel_id, max_attempts),
                lvl=Script.ERROR,
            )
            try:
                xbmcgui.Dialog().notification(
                    "JioTV", "Stream ended and could not reconnect"
                )
            except Exception:
                pass
            return

        Script.log(
            "RECONNECT: stream died on channel %s; reconnect attempt %d/%d"
            % (channel_id, attempt, max_attempts),
            lvl=Script.WARNING,
        )

        info = None
        try:
            info = refresh()
        except Exception as e:
            Script.log("RECONNECT: refresh() raised: %s" % e, lvl=Script.ERROR)
        if superseded() or watch.stopped or mon.abortRequested():
            return
        if not info or not info.get("url"):
            Script.log(
                "RECONNECT: could not resolve a fresh stream; retrying",
                lvl=Script.ERROR,
            )
            xbmc.sleep(REFRESH_BACKOFF * 1000)
            dead = True
            continue

        try:
            watch._restarting = True
            Script.log(
                "RECONNECT: restarting playback: %s" % info.get("url"),
                lvl=Script.INFO,
            )
            watch.play(info["url"], _make_listitem(info))
        except Exception as e:
            Script.log("RECONNECT: play() raised: %s" % e, lvl=Script.ERROR)
            dead = True
        finally:
            # Give Kodi a moment to open the new stream before clearing the
            # guard, then check whether it actually started.
            waited = 0
            while waited < RESTART_TIMEOUT * 2:
                if watch.isPlaying() or watch.stopped or mon.abortRequested():
                    break
                xbmc.sleep(500)
                waited += 1
            watch._restarting = False

        if mon.abortRequested() or watch.stopped:
            return
        if not watch.isPlaying():
            # Restart did not take; count it and try again.
            dead = True

    Script.log(
        "RECONNECT: exiting for channel %s (stopped=%s abort=%s superseded=%s)"
        % (channel_id, watch.stopped, mon.abortRequested(), superseded()),
        lvl=Script.DEBUG,
    )


def start_watchdog(channel_id, refresh, max_attempts=MAX_ATTEMPTS):
    """Spawn the reconnect watcher for the current playback session."""
    # Claim the reconnect token: any older watcher sees the mismatch and
    # exits, so only one watcher ever restarts the player.
    token = uuid4().hex
    try:
        xbmcgui.Window(10000).setProperty(TOKEN_PROP, token)
    except Exception:
        token = None  # no cross-session tracking; single-session mode
    thread = threading.Thread(
        target=watchdog,
        args=(channel_id, refresh, token),
        kwargs={"max_attempts": max_attempts},
        name="jiotv-reconnect",
    )
    # Non-daemon on purpose: Kodi keeps the plugin script alive while the
    # watcher monitors playback (the watcher exits on stop/shutdown).
    thread.start()
