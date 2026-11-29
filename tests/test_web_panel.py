"""Static checks for the admin panel's voice-log tab (the panel has no JS test runner)."""
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
FILTERS = ("wake", "speaker", "session", "transcript", "tool", "audio", "notice", "error")


def test_voice_log_tab_and_controls_are_in_the_markup():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<button data-tab="voicelog">' in html
    assert '<section id="tab-voicelog" class="tab card" hidden>' in html
    for control in ("voicelog-pause", "voicelog-copy", "voicelog-status", "voicelog-filters", "voicelog-lines"):
        assert f'id="{control}"' in html
    # Strict CSP: external script only, no inline handlers or styles.
    assert '<script src="/app.js" defer></script>' in html
    assert '<script>' not in html and '<style' not in html
    assert 'onclick=' not in html and 'style=' not in html


def test_voice_log_feed_is_wired_with_backoff_and_session_grouping():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "api('/voice/events?limit=200')" in js
    assert "new EventSource('/api/voice/stream?since=' + voiceLog.lastId)" in js
    assert "Math.min(delay * 2, 15000)" in js                    # 1s -> 15s reconnect backoff
    assert "if (t.dataset.tab === 'voicelog') openVoiceLog(); else closeVoiceLog();" in js
    assert "MAX_VOICE_LINES = 500" in js and "while (voiceLog.events.length > MAX_VOICE_LINES)" in js
    assert "g.ended ? ' · ' + formatVoiceDuration(g.duration) : ' · running'" in js
    assert "navigator.clipboard.writeText(lines.join('\\n'))" in js
    assert "voiceLog.filters.has(voiceCategory(ev))" in js
    assert "'client.log'" in js and "'client.log': 'notice'" in js   # wake program logs reach the panel
    assert "kind === 'client.log'" in js
    # No server string may be inserted as markup.
    code = "\n".join(line for line in js.splitlines() if not line.lstrip().startswith("//"))
    assert "innerHTML" not in code and "insertAdjacentHTML" not in code


def test_start_voice_keeps_the_microphone_reachable_and_approval_polling_stops():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    start = js.index("async function startVoice()")
    got_mic = js.index("getUserMedia", start)
    assigned = js.index("mic = { stream, node: null, src: null }", got_mic)
    opened_ws = js.index("ws = new WebSocket", got_mic)
    assert got_mic < assigned < opened_ws
    assert "if (mic.src) mic.src.disconnect(); if (mic.node) mic.node.disconnect();" in js
    assert "approvalTimer = setInterval(refreshApprovals, 5000)" in js
    assert "clearInterval(approvalTimer)" in js
    assert "err.status === 401" in js
    assert "closeVoiceLog(); stopApprovalPolling(); stopWake(); stopVoice();" in js
    assert "closeVoiceLog(); stopApprovalPolling(); stopWake(); stopVoice();" in js[js.index("window.addEventListener('beforeunload'"):]


def test_always_listening_toggle_uses_the_hub_and_releases_audio():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert '<input type="checkbox" id="wake-toggle">' in html
    assert "$('wake-row').hidden = !me.wake_available;" in js
    assert "new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/wake-live`)" in js
    assert "function releaseWakeAudio()" in js
    assert "if (m.text === 'Wake service unavailable')" in js
    start = js.index("async function startVoice()")
    assert "stopWake();" in js[start:js.index("function onVoiceJson", start)]


def test_badge_styles_exist_for_every_filter():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".voice-badge {" in css and ".voice-log {" in css
    for kind in FILTERS:
        assert f".voice-badge.{kind}" in css


def test_app_js_passes_node_check():
    node = shutil.which("node")
    assert node is not None, "node is required for the panel syntax check"
    result = subprocess.run([node, "--check", str(WEB / "app.js")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
