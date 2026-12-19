"""XVidGrab Desktop - in-app search collector (embedded Chromium webview).

v1.2.0: search pages no longer open an external Edge window.  The page loads
in a window INSIDE the app (PySide6 QtWebEngine - the same Chromium engine
Edge uses), so when X asks for a login you log in right there in the XVidGrab
window.  No browser windows, no profiles to manage, nothing outside the app.

The session lives in a dedicated persistent profile (~/XVidGrab-WebViewProfile)
- log in once and every later search (and every later app start) reuses it,
exactly like a normal browser remembering you.

Same collection engine as before: auto-scroll the results to the very end,
harvest every video card (extension v1.2.0 DOM rules), then resolve each post
through the public syndication engine into the normal download list.

Developed by www.3SVerse.com - part of the 3SVerse suite.
MIT licensed - see LICENSE.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

import xgrab_core as core
import xgrab_search as xsearch

__all__ = [
    "webengine_available",
    "run_search_dialog",
    "run_page_dialog_async",
    "clean_user_agent",
    "parse_harvest",
    "merge_harvest",
    "resolve_via_authenticated_browser",
    "fetch_bytes_via_browser",
    "build_dm_items",
    "shutdown_resolve_view",
    "WEBVIEW_PROFILE_DIR",
]

# Persistent webview profile - log in once, reused by every later run
# (separate from the legacy Edge profile so the two never collide).
WEBVIEW_PROFILE_DIR = os.path.join(
    os.path.expanduser("~"), "XVidGrab-WebViewProfile"
)

# How often the loading phase polls the page (seconds) and how long a
# runJavaScript callback may stall before the watchdog calls it quits.
POLL_INTERVAL = 2.0
STALL_TIMEOUT = 90.0
MAX_LOGIN_RELOADS = 5

# strip the "QtWebEngine/6.8 " token so x.com sees a normal Chromium browser
_UA_QT_TOKEN_RE = re.compile(r"QtWebEngine/[0-9.]+\s*")


# --------------------------------------------------------------------------
# Pure helpers (unit-testable without Qt / without a display)
# --------------------------------------------------------------------------

# --- AUTO-TOOLTIP (hover) injection: Qt buttons get a tooltip matching their label ---
def _install_auto_tooltips_qt():
    try:
        from PySide6 import QtWidgets
    except Exception:
        return

    def _patch(cls):
        if getattr(cls, '_auto_tip_patched', False):
            return
        _orig_init = cls.__init__

        def _patched_init(self, *a, **kw):
            _orig_init(self, *a, **kw)
            try:
                t = self.text()
                if t and str(t).strip():
                    self.setToolTip(str(t).strip())
            except Exception:
                pass

        cls.__init__ = _patched_init
        _orig_set_text = cls.setText

        def _patched_set_text(self, text):
            _orig_set_text(self, text)
            try:
                if text and str(text).strip():
                    self.setToolTip(str(text).strip())
            except Exception:
                pass

        cls.setText = _patched_set_text
        cls._auto_tip_patched = True

    for _cls in (QtWidgets.QPushButton, QtWidgets.QToolButton):
        try:
            _patch(_cls)
        except Exception:
            pass


_install_auto_tooltips_qt()
# --- END AUTO-TOOLTIP injection ---

def clean_user_agent(ua: str) -> str:
    """Remove the ``QtWebEngine/x.y`` token from a user-agent string.

    ``... (KHTML, like Gecko) QtWebEngine/6.8 Chrome/131.0.0.0 Safari/537.36``
    becomes ``... (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36`` - the
    real Chromium version stays, so the page still gets accurate capability
    hints while the embedded fingerprint stops announcing itself.
    """
    if not ua:
        return ua or ""
    return _UA_QT_TOKEN_RE.sub("", ua).strip()


def parse_harvest(raw) -> dict:
    """Parse a runJavaScript / execute_script result into a dict."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def merge_harvest(found: dict, payload: dict) -> tuple[int, int]:
    """Merge one COLLECT_JS payload into *found* (id -> {"user","text"}).

    Returns ``(n, h)`` - cards mounted in this pass and the page height, the
    same contract as ``SearchCollector._harvest``.
    """
    for rec in payload.get("items") or []:
        tid = str(rec.get("id") or "")
        if not tid.isdigit():
            continue
        if tid not in found:
            found[tid] = {
                "user": rec.get("user") or "",
                "text": rec.get("text") or "",
            }
    return int(payload.get("n") or 0), int(payload.get("h") or 0)


# DM video URLs group by their shared path prefix: the variant segment
# (codec + resolution + filename) differs per rendition of ONE video.
_DM_VARIANT_RE = re.compile(
    r"^(.*?/)(?:vid(?:eo)?/[^/]+/\d+x\d+/[^/?]+|[^/?]+\.mp4(?:\?.*)?)$"
)


def build_dm_items(urls: list, posters=None) -> list:
    """Turn video CDN URLs captured from a DM chat into VideoItems.

    One item per video (all captured renditions grouped as its formats),
    best resolution first. Posters, when captured, are attached in order
    so the list shows real thumbnails instead of placeholders. Pure helper
    (no Qt needed) - used by the GUI when a chat collection finishes.
    """
    posters = [p for p in (posters or []) if p]
    groups: dict = {}
    order: list = []
    for u in urls:
        if not (u.endswith(".mp4") or ".mp4?" in u):
            continue  # m3u8 playlists have no direct MP4 use here
        m = _DM_VARIANT_RE.match(u)
        key = m.group(1) if m else u
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(u)
    items: list = []
    for i, key in enumerate(order, start=1):
        fmts = []
        for u in groups[key]:
            w, h = core._dims_from_url(u)
            fmts.append(
                core.VideoFormat(
                    content_type="video/mp4",
                    width=w,
                    height=h,
                    bitrate=0,
                    url=u,
                )
            )
        fmts.sort(key=lambda f: (f.height * f.width), reverse=True)
        if not fmts:
            continue
        items.append(
            core.VideoItem(
                tweet_id=f"dm-{i}",
                index=i,
                total=len(order),
                uploader="dm",
                text="",
                duration_ms=None,
                media_type="video",
                thumbnail_url=posters[i - 1] if i <= len(posters) else "",
                formats=fmts,
                webpage_url="",
            )
        )
    return items


def webengine_available() -> bool:
    """True when the embedded browser (QtWebEngine) can be used."""
    return _QT_OK


def iife(js: str) -> str:
    """Wrap *js* in an immediately-invoked function expression.

    ``STATE_JS`` / ``COLLECT_JS`` end in a top-level ``return`` - valid for
    selenium's ``execute_script`` (which wraps scripts in a function body)
    but a SyntaxError for ``QWebEnginePage.runJavaScript`` (a classic
    script).  Wrapping in ``(function(){ ... })()`` keeps the return and
    works everywhere.
    """
    return "(function(){" + (js or "") + "})()"


# The dialog restyles itself with the same palette as the main window, but
# this module cannot import the GUI module (circular import), so the hex
# values live here, mirrored from xvidgrab_desktop.py.
_PALETTE = {
    "BG": "#07060b",
    "SURFACE": "#0d0c14",
    "CARD": "#16141f",
    "BORDER": "#232130",
    "TEXT": "#f5f1e6",
    "AMBER": "#f5c518",
}


def core_hex(name: str) -> str:
    """Palette lookup for the dialog stylesheet (mirror of the main QSS)."""
    return _PALETTE[name]


def tweet_from_graphql(payloads, tweet_id: str) -> dict | None:
    """Find *tweet_id* in captured X web GraphQL responses (TweetDetail /
    TweetResultByRestId) and reshape it into the syndication layout that
    core.parse_videos() already understands. Returns None when the tweet
    is not in any payload."""
    def find(node):
        if isinstance(node, dict):
            if str(node.get("rest_id") or "") == tweet_id and isinstance(node.get("legacy"), dict):
                return node
            for v in node.values():
                hit = find(v)
                if hit is not None:
                    return hit
        elif isinstance(node, list):
            for v in node:
                hit = find(v)
                if hit is not None:
                    return hit
        return None

    def reshape(node) -> dict:
        if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
            node = node["tweet"]
        legacy = node.get("legacy") or {}
        user = ((node.get("core") or {}).get("user_results") or {}).get("result") or {}
        screen = (user.get("core") or {}).get("screen_name") or (user.get("legacy") or {}).get("screen_name") or "x"
        out = {
            "id_str": str(node.get("rest_id") or legacy.get("id_str") or ""),
            "text": legacy.get("full_text") or "",
            "user": {"screen_name": screen},
            "mediaDetails": (legacy.get("extended_entities") or {}).get("media") or [],
        }
        quoted = (node.get("quoted_status_result") or {}).get("result")
        if isinstance(quoted, dict):
            out["quoted_tweet"] = reshape(quoted)
        return out

    for raw in payloads or []:
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        node = find(data)
        if node is not None:
            return reshape(node)
    return None


# --------------------------------------------------------------------------
# Qt section - everything below needs PySide6 + QtWebEngineWidgets, and is
# guarded so the module stays importable (and testable) without them.
# --------------------------------------------------------------------------

try:  # pragma: no cover - exercised implicitly by the import machinery
    from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, QUrl
    from PySide6.QtWidgets import (
        QApplication,
        QDialog,
        QHBoxLayout,
        QLabel,
        QPushButton,
        QVBoxLayout,
    )
    from PySide6.QtWebEngineCore import (
        QWebEnginePage,
        QWebEngineProfile,
        QWebEngineScript,
        QWebEngineUrlRequestInterceptor,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView

    _QT_OK = True
except Exception:  # noqa: BLE001 - any missing piece disables the webview
    _QT_OK = False


if _QT_OK:

    _shared_profile = None

    def shared_profile():
        """One persistent Chromium profile for the whole app lifetime.

        Parented to the QApplication (not to any dialog) so closing a search
        window never tears the cookie store down mid-write - the login made
        in one search carries over to the next and to the next app start.
        """
        global _shared_profile
        if _shared_profile is None:
            prof = QWebEngineProfile("xvidgrab", QApplication.instance())
            prof.setPersistentStoragePath(WEBVIEW_PROFILE_DIR)
            prof.setCachePath(os.path.join(WEBVIEW_PROFILE_DIR, "Cache"))
            prof.setPersistentCookiesPolicy(
                QWebEngineProfile.ForcePersistentCookies
            )
            prof.setHttpUserAgent(clean_user_agent(prof.httpUserAgent()))
            _shared_profile = prof
        return _shared_profile

    # ----------------------------------------------------------------
    # Authenticated resolve: recover a video the public syndication API
    # refuses (TombstoneError - age-restricted/sensitive/limited) by
    # loading the post in the app's own logged-in browser session and
    # watching for its real video CDN requests, the way a human browsing
    # the page would see them load. The public API has no login at all,
    # so this is the only way this app can ever reach that content.
    # ----------------------------------------------------------------
    _VIDEO_CDN_RE = re.compile(
        r"https://video\.twimg\.com/[^\s\"']+\.(?:mp4|m3u8)(?:\?[^\s\"']*)?"
    )
    # Video poster/thumbnail images (pbs.twimg.com *video_thumb* paths) -
    # recorded so items recovered through the authenticated browser still
    # get a real thumbnail instead of a blank placeholder.
    _POSTER_CDN_RE = re.compile(
        r"https://pbs\.twimg\.com/[^\s\"']*"
        r"(?:ext_tw_video_thumb|amplify_video_thumb|tweet_video_thumb|"
        r"dm_video_thumb|ext_tw_dm_video_thumb|video_thumb)"
        r"[^\s\"']*\.(?:jpg|png|webp)(?:\?[^\s\"']*)?",
        re.IGNORECASE,
    )

    # How long the gate/thumbnail click-through polls for, and how often -
    # X's React hydration time varies with network/render speed, so this
    # keeps retrying across the whole window rather than guessing one delay.
    RESOLVE_CLICK_INTERVAL_MS = 350
    RESOLVE_CLICK_MAX_TRIES = 18          # 18 * 350ms = 6.3s of retrying
    RESOLVE_SETTLE_MS = 6500              # Python-side wait >= the JS retry window

    class _VideoCaptureInterceptor(QWebEngineUrlRequestInterceptor):
        """Watches every request on the shared profile. Two modes:

        - target mode (resolve_via_authenticated_browser): only records
          requests whose originating page contains the tweet id being
          resolved. x.com/i/status/<id> (what we navigate to) redirects to
          the canonical x.com/<user>/status/<id>, so matching by id-in-url
          is the only reliable scope - an exact URL match would record
          nothing, ever.
        - capture-all mode (DM chat collection): records every video CDN
          request from any page while the chat collector is open. DM
          messages have no tweet articles or ids at all, so the page's own
          network traffic is the only data source.

        Both modes also record video poster/thumb URLs so the GUI can show
        real thumbnails for recovered items.
        """

        def __init__(self) -> None:
            super().__init__()
            self.target_tweet_id = ""
            self.capture_all = False
            self.found: list[str] = []
            self.posters: list[str] = []

        def interceptRequest(self, info) -> None:  # noqa: N802 - Qt override
            try:
                if self.capture_all:
                    scoped = True
                elif self.target_tweet_id:
                    scoped = (
                        self.target_tweet_id
                        in info.firstPartyUrl().toString()
                    )
                else:
                    scoped = False
                if not scoped:
                    return
                url = info.requestUrl().toString()
                if _VIDEO_CDN_RE.match(url):
                    self.found.append(url)
                elif _POSTER_CDN_RE.match(url):
                    self.posters.append(url)
            except Exception:
                pass  # must never raise - that can take the page load down with it

    _capture_interceptor = None

    def _ensure_interceptor():
        global _capture_interceptor
        if _capture_interceptor is None:
            _capture_interceptor = _VideoCaptureInterceptor()
            shared_profile().setUrlRequestInterceptor(_capture_interceptor)
        return _capture_interceptor

    def _video_items_from_urls(
        tweet_id: str,
        urls: list[str],
        poster: str = "",
        uploader: str = "x",
        webpage_url: str = "",
    ) -> list:
        mp4s = [u for u in urls if u.endswith(".mp4") or ".mp4?" in u]
        fmts = []
        for u in mp4s:
            w, h = core._dims_from_url(u)
            fmts.append(
                core.VideoFormat(
                    content_type="video/mp4", width=w, height=h, bitrate=0, url=u
                )
            )
        by_res = {}
        for f in fmts:
            res = (f.width, f.height)
            if res not in by_res:  # first seen at each resolution wins
                by_res[res] = f
        fmts = sorted(
            by_res.values(), key=lambda f: (f.height * f.width), reverse=True
        )
        if not fmts:
            return []
        return [
            core.VideoItem(
                tweet_id=tweet_id,
                index=1,
                total=1,
                uploader=uploader,
                text="",
                duration_ms=None,
                media_type="video",
                thumbnail_url=poster or "",
                formats=fmts,
                webpage_url=webpage_url or f"https://x.com/i/status/{tweet_id}",
            )
        ]

    def _dump_resolve_debug(page, tweet_id: str, loaded: bool, found_urls: list) -> None:
        """Save what the authenticated-browser resolve actually saw when it
        comes back empty - page title, a text snippet, and whatever video
        URLs (if any) the interceptor did catch. Diagnosing this blind a
        second time isn't useful; this gives something concrete to look at
        instead of guessing again."""
        try:
            info = {"title": "", "snippet": ""}
            inner_loop = QEventLoop()

            def on_result(value) -> None:
                if isinstance(value, dict):
                    info["title"] = str(value.get("title") or "")
                    info["snippet"] = str(value.get("snippet") or "")[:600]
                inner_loop.quit()

            def parse_and_call(raw) -> None:
                try:
                    on_result(json.loads(raw) if isinstance(raw, str) else {})
                except Exception:
                    on_result({})

            page.runJavaScript(iife(
                "return JSON.stringify({"
                "  title: document.title || '',"
                "  snippet: (document.body ? document.body.innerText : '').slice(0, 600)"
                "});"
            ), parse_and_call)
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(inner_loop.quit)
            timer.start(2000)
            inner_loop.exec()
            timer.stop()

            debug_dir = os.path.join(core.default_download_dir(), "debug")
            os.makedirs(debug_dir, exist_ok=True)
            path = os.path.join(debug_dir, f"{tweet_id}_authresolve.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"tweet_id: {tweet_id}\n")
                f.write(f"page_loaded: {loaded}\n")
                f.write(f"video_urls_captured: {len(found_urls)}\n")
                for u in found_urls:
                    f.write(f"  - {u}\n")
                f.write(f"page_title: {info['title']}\n")
                f.write(f"page_text_snippet:\n{info['snippet']}\n")
        except Exception:
            pass  # diagnostics must never break the actual resolve

    _resolve_view = None
    _resolve_page = None

    _GQL_CAPTURE_JS = r"""
(function(){
  if (window.__xvgGql) return;
  window.__xvgGql = [];
  var RE = /\/i\/api\/graphql\/[^\/]+\/(TweetDetail|TweetResultByRestId)/;
  function keep(t){ try { if (t) { window.__xvgGql.push(t); if (window.__xvgGql.length > 6) window.__xvgGql.shift(); } } catch(e){} }
  var of = window.fetch;
  if (of) window.fetch = function(input, init){
    var u = (typeof input === 'string') ? input : (input && input.url) || '';
    var p = of.apply(this, arguments);
    if (RE.test(u)) p.then(function(r){ r.clone().text().then(keep).catch(function(){}); }).catch(function(){});
    return p;
  };
  var oo = XMLHttpRequest.prototype.open, os = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(m, u){ this.__xvgU = String(u || ''); return oo.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function(){
    var x = this;
    if (RE.test(x.__xvgU || '')) x.addEventListener('load', function(){
      try { keep(x.responseType === '' || x.responseType === 'text' ? x.responseText : JSON.stringify(x.response)); } catch(e){}
    });
    return os.apply(this, arguments);
  };
})();
"""

    GQL_WAIT_MS = 6000
    GQL_POLL_MS = 300

    def _await_graphql_tweet(page, tweet_id: str):
        """Poll the page's captured GraphQL responses until *tweet_id*
        shows up (or GQL_WAIT_MS passes). Returns the reshaped tweet dict
        or None."""
        deadline = time.monotonic() + GQL_WAIT_MS / 1000.0
        while time.monotonic() < deadline:
            box = {"v": None}
            loop = QEventLoop()

            def got(value) -> None:
                box["v"] = value
                loop.quit()

            page.runJavaScript(
                "JSON.stringify(window.__xvgGql || [])", got
            )
            t = QTimer()
            t.setSingleShot(True)
            t.timeout.connect(loop.quit)
            t.start(1500)
            loop.exec()
            t.stop()
            try:
                payloads = json.loads(box["v"]) if isinstance(box["v"], str) else []
            except ValueError:
                payloads = []
            tweet = tweet_from_graphql(payloads, tweet_id)
            if tweet is not None:
                return tweet
            pause = QEventLoop()
            QTimer.singleShot(GQL_POLL_MS, pause.quit)
            pause.exec()
        return None

    def _ensure_resolve_view():
        """One hidden, off-screen QWebEngineView reused for every resolve,
        instead of a fresh view+page per tweet. Two reasons: (1) repeatedly
        creating/tearing down QWebEngineView/Page instances (each backed by
        its own QtWebEngine child process) is slow across a big batch, and
        (2) a deleteLater()'d view/page can outlive app.exec() returning if
        the event loop stops before the deferred deletion actually runs,
        leaving its QtWebEngine child process orphaned in the background
        after the main window closes. A single long-lived instance, torn
        down explicitly via shutdown_resolve_view() on app exit, avoids
        both.
        """
        global _resolve_view, _resolve_page
        if _resolve_view is None:
            _resolve_page = QWebEnginePage(shared_profile())
            # Record X's own TweetDetail/TweetResultByRestId GraphQL
            # responses as the page makes them. They are sent with the
            # logged-in session's headers, so they carry the full video
            # variants even for posts the public syndication API refuses -
            # no query ids or tokens to hard-code, and no need to wait for
            # the player to mount.
            cap = QWebEngineScript()
            cap.setName("xvidgrab-gql-capture")
            cap.setInjectionPoint(QWebEngineScript.DocumentCreation)
            cap.setWorldId(QWebEngineScript.MainWorld)
            cap.setRunsOnSubFrames(False)
            cap.setSourceCode(_GQL_CAPTURE_JS)
            _resolve_page.scripts().insert(cap)
            # A bare QWebEnginePage with no attached view has no real
            # viewport - X (like most modern sites) only mounts the actual
            # video player when its element is "visible"
            # (IntersectionObserver), which never fires with no viewport at
            # all. A real, sized QWebEngineView gives it one; moving the
            # view far off-screen before showing it keeps it genuinely
            # invisible to the user while still getting a real native
            # window and a working compositor/viewport underneath.
            _resolve_view = QWebEngineView()
            _resolve_view.setPage(_resolve_page)
            _resolve_view.resize(1000, 1400)
            _resolve_view.move(-32000, -32000)
            # NOT shown here - see resolve_via_authenticated_browser(). A
            # QWidget counts as an open top-level window for Qt's "quit
            # when the last window closes" the moment .show() runs, even
            # positioned off-screen - leaving it shown for the rest of the
            # app's life is exactly what stopped the main window's close
            # from ever actually quitting the app.
        return _resolve_view, _resolve_page

    def shutdown_resolve_view():
        """Explicitly tear down the reused resolve view/page. Call this
        from the app's aboutToQuit (or equivalent shutdown path) - relying
        on Qt/Python object teardown alone at process exit is exactly what
        leaves a QtWebEngine child process running in the background after
        the main window closes."""
        global _resolve_view, _resolve_page
        if _resolve_view is not None:
            try:
                _resolve_view.setPage(None)
                _resolve_view.close()
                _resolve_view.deleteLater()
            except Exception:
                pass
            _resolve_view = None
        if _resolve_page is not None:
            try:
                _resolve_page.deleteLater()
            except Exception:
                pass
            _resolve_page = None

    def resolve_via_authenticated_browser(tweet_id: str, timeout: float = 8.0):
        """Load the post in the logged-in browser session and watch its
        real network traffic for video CDN URLs. MUST be called from the
        GUI thread - QtWebEngine requires it; a background worker reaches
        this through a Qt signal/blocking-queued-connection bridge, same
        pattern as every other GUI-thread handoff in this app. Returns
        list[core.VideoItem] (possibly empty) or None if the page itself
        never loaded (offline, blocked, etc).
        """
        interceptor = _ensure_interceptor()
        view, page = _ensure_resolve_view()
        # Only open for the duration of this one resolve - see
        # _ensure_resolve_view()'s note on why leaving it permanently shown
        # blocks the app from ever quitting when the main window closes.
        view.show()
        url = f"https://x.com/i/status/{tweet_id}"
        interceptor.target_tweet_id = tweet_id
        interceptor.found = []
        interceptor.posters = []

        state = {"loaded": False}
        loop = QEventLoop()

        def on_load(ok) -> None:
            state["loaded"] = True
            loop.quit()

        page.loadFinished.connect(on_load)
        page.setUrl(QUrl(url))

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(int(timeout * 1000))
        loop.exec()
        timer.stop()
        try:
            page.loadFinished.disconnect(on_load)
        except Exception:
            pass  # the shared page is reused - never leave a stale
            # per-call connection attached, or every future resolve's
            # loadFinished would also re-fire every earlier call's closure

        if state["loaded"]:
            tweet = _await_graphql_tweet(page, tweet_id)
            if tweet is not None:
                interceptor.target_tweet_id = ""
                view.hide()
                # authoritative answer from X itself: the post's real
                # videos, or [] when it genuinely has none
                return core.parse_videos(tweet, tweet_id)

        if state["loaded"]:
            # Two separate things can block the real <video> from ever
            # mounting, confirmed from real debug_authresolve.txt dumps:
            # (1) a sensitive-content interstitial ("Content warning:
            # Nudity... Show" - the button says "Show", not "View") that
            # must be clicked before anything else renders; (2) even with
            # no warning at all, the player itself is a click-to-mount
            # thumbnail/poster - X doesn't create the <video> element until
            # that's clicked, so just calling .play() on a <video> that
            # doesn't exist yet is a no-op.
            #
            # A fixed-delay guess (click at 0ms, retry at 700ms) was STILL
            # too early in real testing - X's React hydration of the tweet
            # (and the gate/player inside it) can take longer than that,
            # variably, depending on network/render speed. The debug dump
            # taken at the END of the full settle window DID show the gate
            # text correctly, proving the content eventually renders - the
            # fixed delays just didn't wait long enough. Poll instead: keep
            # retrying both clicks every 350ms for the whole settle window,
            # so whenever hydration actually finishes, the very next tick
            # catches it - no more guessing a single "right" delay.
            try:
                page.runJavaScript(iife(
                    "function clickByText(re){"
                    "  var nodes = document.querySelectorAll(\"div[role='button'],span,button\");"
                    "  for (var i = 0; i < nodes.length; i++) {"
                    "    var t = (nodes[i].innerText || '').trim();"
                    "    if (re.test(t)) { nodes[i].click(); return true; }"
                    "  }"
                    "  return false;"
                    "}"
                    "function clickVideoArea(){"
                    "  var el = document.querySelector("
                    "    \"[data-testid='videoComponent'],[data-testid='videoPlayer'],\"+"
                    "    \"[data-testid='playButton'],[aria-label='Play'],[aria-label='Play Video']\");"
                    "  if (el) { el.click(); return true; }"
                    "  return false;"
                    "}"
                    "function nudgePlay(){"
                    "  var v = document.querySelector('video');"
                    "  if (v) { v.muted = true; v.play().catch(function(){}); return !!v; }"
                    "  return false;"
                    "}"
                    f"var tries = 0, maxTries = {RESOLVE_CLICK_MAX_TRIES};"
                    "var timer = setInterval(function(){"
                    "  tries++;"
                    "  clickByText(/^(show|view)$/i);"
                    "  clickVideoArea();"
                    "  nudgePlay();"
                    "  if (tries >= maxTries) clearInterval(timer);"
                    f"}}, {RESOLVE_CLICK_INTERVAL_MS});"
                ))
            except Exception:
                pass
            settle = QEventLoop()
            settle_timer = QTimer()
            settle_timer.setSingleShot(True)
            settle_timer.timeout.connect(settle.quit)
            settle_timer.start(RESOLVE_SETTLE_MS)
            settle.exec()

        interceptor.target_tweet_id = ""  # stop recording, keep the view/page
        # for the next resolve - shutdown_resolve_view() tears it down for
        # real, once, at app exit (see its docstring for why).
        urls = list(dict.fromkeys(interceptor.found))  # de-dup, keep order
        poster = next(iter(dict.fromkeys(interceptor.posters)), "")
        items = (
            _video_items_from_urls(
                tweet_id, urls, poster=poster,
                webpage_url=f"https://x.com/i/status/{tweet_id}",
            )
            if state["loaded"]
            else []
        )
        if not items:
            _dump_resolve_debug(page, tweet_id, state["loaded"], urls)
        view.hide()  # closed between resolves - see the .show() note above
        if not state["loaded"]:
            return None
        return items

    def fetch_bytes_via_browser(url: str, timeout: float = 12.0) -> bytes | None:
        """Fetch *url*'s bytes through the embedded browser session.

        Thumbnail fallback for machines where the direct (Python) request
        to pbs.twimg.com fails - VPN/proxy setups where the browser's
        network stack works but plain urllib does not. Navigates the shared
        off-screen page to the image and reads it back via a same-origin
        canvas (navigated-to images are same-origin to their own document,
        so the canvas is not tainted and toDataURL succeeds).

        MUST be called from the GUI thread (QtWebEngine requirement); worker
        threads reach it through the same blocking-queued-connection bridge
        as the authenticated resolve. Returns image bytes, or None.
        """
        if not _QT_OK:
            return None
        try:
            view, page = _ensure_resolve_view()
            view.show()
            state = {"loaded": False}
            loop = QEventLoop()

            def on_load(ok) -> None:
                state["loaded"] = True
                loop.quit()

            page.loadFinished.connect(on_load)
            page.setUrl(QUrl(url))
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(int(timeout * 1000))
            loop.exec()
            timer.stop()
            try:
                page.loadFinished.disconnect(on_load)
            except Exception:
                pass
            if not state["loaded"]:
                view.hide()
                return None

            result = {"data": ""}
            grab_loop = QEventLoop()

            def on_canvas(value) -> None:
                result["data"] = value if isinstance(value, str) else ""
                grab_loop.quit()

            page.runJavaScript(
                "(function(){"
                "  var img = document.querySelector('img');"
                "  if (!img) { return ''; }"
                "  var c = document.createElement('canvas');"
                "  c.width = img.naturalWidth; c.height = img.naturalHeight;"
                "  c.getContext('2d').drawImage(img, 0, 0);"
                "  return c.toDataURL('image/png');"
                "})()",
                on_canvas,
            )
            grab_timer = QTimer()
            grab_timer.setSingleShot(True)
            grab_timer.timeout.connect(grab_loop.quit)
            grab_timer.start(8000)
            grab_loop.exec()
            grab_timer.stop()

            view.hide()
            data = result["data"]
            if not data.startswith("data:image"):
                return None
            import base64

            return base64.b64decode(data.split(",", 1)[1])
        except Exception:
            try:
                view.hide()
            except Exception:
                pass
            return None

    class SearchWebViewDialog(QDialog):
        """In-app browser window: load, log in (here!), scroll, harvest.

        Works for ANY x.com page - search results, profile timelines,
        /media tabs, lists, bookmarks - and, in a special chat mode, DM
        conversations (x.com/i/chat/...), whose videos carry no tweet ids
        and are recovered from the page's own network traffic instead.
        """

        def __init__(
            self, parent, url: str, stop_event=None, on_new_ids=None,
            modal: bool = True, headless: bool = True,
        ) -> None:
            super().__init__(parent)
            # HEADLESS by default: the collector runs in a real, sized
            # window (X only mounts its video players inside a live
            # viewport - same reason as the resolve view) parked far
            # off-screen as a tool window: no taskbar button, no focus
            # steal, nothing on screen. Progress shows in the main window's
            # status line. The window only comes on screen when X asks for
            # a login (see _reveal), and goes back off-screen afterwards.
            self.headless = headless
            self._revealed = not headless
            if headless:
                self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
                self.setAttribute(Qt.WA_ShowWithoutActivating, True)
            self.kind = xsearch.page_kind(url)  # chat | search | profile | page
            self.setWindowTitle(
                f"{core.APP_NAME} - {self.kind.capitalize()}"
            )
            self.resize(1120, 800)
            self.setModal(modal)
            self.stop_event = stop_event or threading.Event()
            self.search_url = url
            # called with a list of newly-found tweet ids after every scroll
            # pass, so a worker thread can start resolving videos while
            # scrolling is still going instead of waiting for it to finish
            self.on_new_ids = on_new_ids

            # collector state
            self.found: dict[str, dict] = {}
            self.stopped = False
            self.error: str | None = None
            # DM chat capture (kind == "chat" only)
            self.dm_urls: list[str] = []
            self.dm_posters: list[str] = []
            self._phase = "loading"          # loading -> scrolling/chat -> done
            self._told_login = False
            self._login_reloads = 0
            self._load_deadline = (
                time.monotonic() + xsearch.LOGIN_WAIT_SECONDS
            )
            self._page_opened = time.monotonic()
            self._scroll_started = 0.0
            self._last_h = -1
            self._last_count = -1
            self._stable = 0
            self._closed = False
            self._last_cb = time.monotonic()
            self.status_hook = lambda msg: None   # set by run_search_dialog

            self.setStyleSheet(
                f"QDialog {{ background: {core_hex('BG')}; }}"
                f"QLabel {{ color: {core_hex('TEXT')}; background: transparent; }}"
                f"QPushButton {{ background: {core_hex('SURFACE')};"
                f" color: {core_hex('TEXT')}; border: 1px solid"
                f" {core_hex('BORDER')}; border-radius: 6px; padding: 6px 14px;"
                " font-weight: bold; }}"
                f"QPushButton:hover {{ background: {core_hex('CARD')}; }}"
            )

            lay = QVBoxLayout(self)
            lay.setContentsMargins(12, 10, 12, 10)
            lay.setSpacing(6)

            head = QHBoxLayout()
            self.status_lbl = QLabel("Loading the page inside the app...")
            head.addWidget(self.status_lbl, 1)
            self.stop_btn = QPushButton("Stop collecting")
            self.stop_btn.clicked.connect(self._stop)
            head.addWidget(self.stop_btn)
            lay.addLayout(head)

            self.banner = QLabel(
                "X login required - log in RIGHT HERE in this window "
                "(one time only).\nThe collector keeps watching and "
                "continues automatically once you are in."
            )
            self.banner.setWordWrap(True)
            self.banner.setStyleSheet(
                f"background: {core_hex('SURFACE')}; color: {core_hex('AMBER')};"
                " border: 1px solid #6b5a17; border-radius: 6px; padding: 8px;"
                " font-weight: bold;"
            )
            self.banner.setVisible(False)
            lay.addWidget(self.banner)

            self.view = QWebEngineView()
            lay.addWidget(self.view, 1)

            self.profile = shared_profile()
            self.page = QWebEnginePage(self.profile, self.view)
            self.view.setPage(self.page)
            try:
                self.page.setAudioMuted(True)   # no surprise autoplay sound
            except Exception:
                pass
            self.view.renderProcessTerminated.connect(self._on_render_crash)
            self.view.urlChanged.connect(lambda _u: self._ping())

            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.timeout.connect(self._tick)

            self._watchdog = QTimer(self)
            self._watchdog.timeout.connect(self._on_watchdog)

            self.view.load(QUrl(url))
            self._timer.start(int(POLL_INTERVAL * 1000))
            if headless:
                self.move(-32000, -32000)
            self._watchdog.start(10_000)

        # -------------------------------------------------- headless window
        def _reveal(self) -> None:
            """X wants a login: bring the window on screen (centred on the
            main window) so the user can log in right here."""
            if self._revealed or self._closed:
                return
            self._revealed = True
            self.setWindowFlags(Qt.Dialog)
            self.setAttribute(Qt.WA_ShowWithoutActivating, False)
            par = self.parentWidget()
            ref = par.frameGeometry() if par is not None else (
                QApplication.primaryScreen().availableGeometry())
            self.move(ref.center().x() - self.width() // 2,
                      ref.center().y() - self.height() // 2)
            self.show()
            self.raise_()
            self.activateWindow()

        def _conceal(self) -> None:
            """Logged in: back to headless (off-screen, no taskbar)."""
            if not (self.headless and self._revealed) or self._closed:
                return
            self._revealed = False
            self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
            self.move(-32000, -32000)
            self.show()
            par = self.parentWidget()
            if par is not None:
                par.activateWindow()

        def _show_login(self, msg: str | None = None) -> None:
            self.banner.setVisible(True)
            if msg:
                self._set_status(msg)
            else:
                self._set_status(
                    "X login required - the login window is open. Log in "
                    "there once; collecting continues automatically."
                )
            self._reveal()

        # ------------------------------------------------------------ utils
        def _ping(self) -> None:
            self._last_cb = time.monotonic()

        def _set_status(self, msg: str) -> None:
            self.status_lbl.setText(msg)
            try:
                self.status_hook(msg)
            except Exception:
                pass

        def _on_watchdog(self) -> None:
            if self._closed:
                return
            if time.monotonic() - self._last_cb > STALL_TIMEOUT:
                self.error = (
                    "The embedded browser stopped responding.\n"
                    "Press Fetch videos again."
                )
                self._finish()

        def _on_render_crash(self, *_args) -> None:
            if self._closed:
                return
            self.error = (
                "The embedded browser crashed while loading the page.\n"
                "Press Fetch videos again - if it keeps happening, restart "
                "the app."
            )
            self._finish()

        # ------------------------------------------------------ state machine
        def _tick(self) -> None:
            if self._closed:
                return
            if self.stop_event.is_set():
                self._finish(stopped=True)
                return
            if self._phase == "loading":
                if time.monotonic() > self._load_deadline:
                    if self.kind == "chat":
                        self.error = (
                            "The chat did not load.\n"
                            "Log in to X in this window when asked, then "
                            "press Fetch videos again."
                        )
                    else:
                        self.error = (
                            "No posts appeared on the page.\n"
                            "If the window asked you to log in, finish "
                            "logging in and press Fetch videos again."
                        )
                    self._finish()
                    return
                self.page.runJavaScript(iife(xsearch.STATE_JS), self._on_state)
            elif self._phase == "scrolling":
                if (
                    time.monotonic() - self._scroll_started
                    > xsearch.HARD_CAP_SECONDS
                ):
                    self._set_status("Safety cap reached - using what we have.")
                    self._finish()
                    return
                self.page.runJavaScript(iife(xsearch.COLLECT_JS), self._on_collect)
            elif self._phase == "chat":
                if (
                    time.monotonic() - self._scroll_started
                    > xsearch.HARD_CAP_SECONDS
                ):
                    self._set_status("Safety cap reached - using what we have.")
                    self._finish()
                    return
                self.page.runJavaScript(
                    iife(xsearch.DM_SCROLL_JS), self._on_chat_tick
                )

        def _is_on_target(self, url: str) -> bool:
            """True when the browser is still on the page we were asked to
            collect (same path). Used instead of the old search-only URL
            check so profiles, /media, chats and every other link work."""
            cur = QUrl(url).path().rstrip("/")
            tgt = QUrl(self.search_url).path().rstrip("/")
            return bool(cur) and cur == tgt

        def _on_state(self, raw) -> None:
            if self._closed:
                return
            self._ping()
            state = parse_harvest(raw)
            arts = int(state.get("articles") or 0)
            login = bool(state.get("login"))
            url = self.view.url().toString()
            on_target = self._is_on_target(url)

            if self.kind == "chat":
                # Chats render no tweet articles at all; the conversation
                # is ready once it shows a video (or, for video-less chats,
                # after a short grace period). Login first if asked.
                if login:
                    if not self._told_login:
                        self._told_login = True
                        self._show_login(
                            "Log in to see this chat - the login window is "
                            "open, the collector keeps watching..."
                        )
                elif (
                    int(state.get("videos") or 0) > 0
                    or time.monotonic() - self._page_opened
                    > xsearch.CHAT_GRACE_SECONDS
                ):
                    self._begin_chat()
                    return
                self._timer.start(int(POLL_INTERVAL * 1000))
                return

            if arts > 0 and on_target:
                # goal state reached - start the scroll loop
                self.banner.setVisible(False)
                self._conceal()
                self._phase = "scrolling"
                self._scroll_started = time.monotonic()
                self._set_status(
                    "Scrolling the page - collecting videos..."
                )
                self._timer.start(300)
                return

            if login:
                if not self._told_login:
                    self._told_login = True
                    self._show_login()
            elif (
                self._told_login
                and not login
                and arts > 0
                and not on_target
                and self._login_reloads < MAX_LOGIN_RELOADS
            ):
                # logged in but X bounced us elsewhere (usually Home) -
                # come back to the page we were asked to collect
                self._login_reloads += 1
                self.view.load(QUrl(self.search_url))
                self._timer.start(int(POLL_INTERVAL * 1000))
                return

            self._timer.start(int(POLL_INTERVAL * 1000))

        def _on_collect(self, raw) -> None:
            if self._closed or self._phase != "scrolling":
                return
            self._ping()
            before = set(self.found)
            data = parse_harvest(raw)
            _n, h = merge_harvest(self.found, data)
            count = len(self.found)
            if self.on_new_ids:
                new_ids = [tid for tid in self.found if tid not in before]
                if new_ids:
                    try:
                        self.on_new_ids(new_ids)
                    except Exception:
                        pass
            self._set_status(
                f"Scrolling... {count} video post"
                f"{'s' if count != 1 else ''} found"
            )
            self.page.runJavaScript(
                "window.scrollBy(0, Math.max(400, "
                "Math.round(window.innerHeight * 0.9)));",
                lambda _r=None: self._after_scroll(h),
            )

        def _after_scroll(self, h: int) -> None:
            if self._closed:
                return
            self._ping()
            if h == self._last_h and len(self.found) == self._last_count:
                self._stable += 1
            else:
                self._stable = 0
            self._last_h = h
            self._last_count = len(self.found)
            if self._stable >= xsearch.STABLE_ROUNDS:
                self._finish()
                return
            self._timer.start(int(xsearch.SCROLL_STEP_SLEEP * 1000))

        # -------------------------------------------------------- chat mode
        def _begin_chat(self) -> None:
            """DM conversations: switch to the network-capture collector.

            DM videos have no tweet articles or ids, so the videos are
            recovered from the page's own video CDN requests while every
            mounted video is nudged to play and the history scrolls up.
            """
            self.banner.setVisible(False)
            self._conceal()
            self._phase = "chat"
            self._scroll_started = time.monotonic()
            try:
                interceptor = _ensure_interceptor()
                interceptor.capture_all = True
                interceptor.found = []
                interceptor.posters = []
            except Exception:
                pass
            self._set_status("Scrolling the chat - collecting videos...")
            self._timer.start(300)

        def _on_chat_tick(self, raw) -> None:
            if self._closed or self._phase != "chat":
                return
            self._ping()
            data = parse_harvest(raw) or {}
            vids = int(data.get("v") or 0)
            self._set_status(
                f"Scrolling the chat... {vids} video"
                f"{'s' if vids != 1 else ''} on screen"
            )
            top = int(data.get("top") or 0)
            if (
                top == 0
                and time.monotonic() - self._scroll_started > 5.0
            ):
                self._finish()  # history top reached
                return
            if vids == self._last_count and top == self._last_h:
                self._stable += 1
            else:
                self._stable = 0
            self._last_h = top
            self._last_count = vids
            if self._stable >= xsearch.STABLE_ROUNDS:
                self._finish()
                return
            self._timer.start(int(xsearch.SCROLL_STEP_SLEEP * 1000))

        # ------------------------------------------------------------ finish
        def _stop(self) -> None:
            self.stop_event.set()
            self._finish(stopped=True)

        def _finish(self, stopped: bool = False) -> None:
            if self._closed:
                return
            self._closed = True
            self.stopped = stopped or self.stop_event.is_set()
            self._watchdog.stop()
            self._timer.stop()
            if self.kind == "chat":
                # harvest what the network capture recorded, then stop it
                try:
                    interceptor = _ensure_interceptor()
                    self.dm_urls = list(dict.fromkeys(interceptor.found))
                    self.dm_posters = list(dict.fromkeys(interceptor.posters))
                    interceptor.capture_all = False
                except Exception:
                    pass
                if self.dm_urls and not self.error:
                    self._set_status(
                        "Chat collected - preparing the download list..."
                    )
            elif self.found and not self.error:
                self._set_status(
                    f"Collected {len(self.found)} video post"
                    f"{'s' if len(self.found) != 1 else ''} - "
                    "resolving videos..."
                )
            try:
                self.page.runJavaScript(
                    "window.scrollTo(0, 0);", lambda _r=None: None
                )
            except Exception:
                pass
            self.accept()

        def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
            # the X button = Stop (keeps whatever was collected so far)
            self.stop_event.set()
            self.stopped = True
            if not self._closed:
                # collect the chat capture before the flag flips off
                if self.kind == "chat":
                    try:
                        interceptor = _ensure_interceptor()
                        self.dm_urls = list(dict.fromkeys(interceptor.found))
                        self.dm_posters = list(
                            dict.fromkeys(interceptor.posters)
                        )
                        interceptor.capture_all = False
                    except Exception:
                        pass
                else:
                    self._closed = True
            self._watchdog.stop()
            self._timer.stop()
            super().closeEvent(event)

    def run_search_dialog(
        parent, url: str, progress=None, stop_event=None, on_new_ids=None
    ):
        """Open the in-app collection window (modal) and return the result.

        Returns ``{"found": {id: {"user","text"}}, "stopped": bool,
        "error": str | None}``.  Blocks (modal) until the page is fully
        scrolled or the user stops / closes the window; must be called from
        the GUI thread.

        *on_new_ids*, if given, is called with each batch of newly-found
        tweet ids as scrolling happens (same GUI thread) - lets the caller
        start resolving videos in a background thread while the dialog is
        still scrolling, instead of waiting for it to close.
        """
        dlg = SearchWebViewDialog(
            parent, url, stop_event=stop_event, on_new_ids=on_new_ids
        )
        if progress:
            dlg.status_hook = progress
        dlg.exec()
        return {
            "found": dict(dlg.found),
            "stopped": bool(dlg.stopped),
            "error": dlg.error,
            "dm_urls": list(dlg.dm_urls),
            "dm_posters": list(dlg.dm_posters),
            "kind": dlg.kind,
        }

    def run_page_dialog_async(
        parent, url: str, progress=None, stop_event=None, on_new_ids=None,
        on_done=None,
    ):
        """Open the in-app collection window NON-modally and return it.

        Used by the fetch queue: several page links can be waiting, so the
        window must not block the main UI - the user stays able to add more
        links while a page is being collected. *on_done* is called (GUI
        thread, via the dialog's finished signal) with the same result dict
        :func:`run_search_dialog` returns.
        """
        dlg = SearchWebViewDialog(
            parent, url, stop_event=stop_event, on_new_ids=on_new_ids,
            modal=False,
        )
        if progress:
            dlg.status_hook = progress

        def _finished(*_args) -> None:
            try:
                result = {
                    "found": dict(dlg.found),
                    "stopped": bool(dlg.stopped),
                    "error": dlg.error,
                    "dm_urls": list(dlg.dm_urls),
                    "dm_posters": list(dlg.dm_posters),
                    "kind": dlg.kind,
                }
            except Exception:
                result = {
                    "found": {}, "stopped": False, "error": None,
                    "dm_urls": [], "dm_posters": [], "kind": "page",
                }
            if on_done:
                try:
                    on_done(result)
                except Exception:
                    pass
            # the collection window is done - release it (queued pages open
            # fresh windows, so a long multi-link run must not pile up
            # hidden QDialog/WebEngine instances)
            try:
                dlg.deleteLater()
            except Exception:
                pass

        dlg.finished.connect(_finished)
        dlg.show()
        return dlg

else:  # no Qt / no QtWebEngine - keep the module importable anyway

    def run_search_dialog(*_args, **_kwargs):  # pragma: no cover
        raise RuntimeError(
            "The in-app browser (PySide6 QtWebEngine) is not available in "
            "this build."
        )

    def run_page_dialog_async(*_args, **_kwargs):  # pragma: no cover
        raise RuntimeError(
            "The in-app browser (PySide6 QtWebEngine) is not available in "
            "this build."
        )

    def resolve_via_authenticated_browser(*_args, **_kwargs):  # pragma: no cover
        return None

    def fetch_bytes_via_browser(*_args, **_kwargs):  # pragma: no cover
        return None

    def shutdown_resolve_view(*_args, **_kwargs):  # pragma: no cover
        pass
