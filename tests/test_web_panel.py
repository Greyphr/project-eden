"""Static checks for the admin panel's voice-log tab (the panel has no JS test runner)."""
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
FILTERS = ("wake", "speaker", "session", "transcript", "tool", "audio", "notice", "error")


def test_voice_log_tab_and_controls_are_in_the_markup():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<button type="button" data-settings="voice">' in html
    assert '<button type="button" data-settings="history">' in html
    assert '<section id="tab-voiceid" class="settings-card">' in html
    assert '<section id="tab-voicelog" class="settings-pane" data-settings-pane="history" hidden>' in html
    settings = html[html.index('id="tab-settings"'):html.index('id="tab-owner"')]
    assert 'id="vid-enrol-box"' in settings and 'id="voicelog-lines"' in settings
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
    assert "if (parent === 'settings' && setting === 'history') openVoiceLog(); else closeVoiceLog();" in js
    assert "MAX_VOICE_LINES = 500" in js and "while (voiceLog.events.length > MAX_VOICE_LINES)" in js
    assert "g.ended ? ' · ' + formatVoiceDuration(g.duration) : ' · running'" in js
    assert "navigator.clipboard.writeText(lines.join('\\n'))" in js
    assert "voiceLog.filters.has(voiceCategory(ev))" in js
    assert "'client.log'" in js and "'client.log': 'notice'" in js   # wake program logs reach the panel
    assert "kind === 'client.log'" in js
    # No server string may be inserted as markup.
    code = "\n".join(line for line in js.splitlines() if not line.lstrip().startswith("//"))
    assert "innerHTML" not in code and "insertAdjacentHTML" not in code


def test_start_wake_keeps_the_microphone_reachable_and_approval_polling_stops():
    # Was written against startVoice, which is gone with click-to-talk; the same guarantee now covers startWake.
    js = (WEB / "app.js").read_text(encoding="utf-8")
    start = js.index("async function startWake()")
    got_mic = js.index("getUserMedia", start)
    assigned = js.index("wake.mic = { stream, src: null, node: null }", got_mic)
    opened_ws = js.index("wake.ws = new WebSocket", got_mic)
    assert got_mic < assigned < opened_ws
    assert "if (wake.mic.src) wake.mic.src.disconnect(); if (wake.mic.node) wake.mic.node.disconnect();" in js
    assert "approvalTimer = setInterval(() => { refreshApprovals(); refreshNotifications(); }, 5000)" in js
    assert "clearInterval(approvalTimer)" in js
    assert "err.status === 401" in js
    assert "closeVoiceLog(); stopApprovalPolling(); stopWake(); stopSpotify();" in js
    assert "closeVoiceLog(); stopApprovalPolling(); stopWake(); stopSpotify();" in js[js.index("window.addEventListener('beforeunload'"):]


def test_bell_opens_a_local_notifications_center_instead_of_jumping_to_approvals():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    bell = html[html.index('id="bell"'):html.index('>', html.index('id="bell"')) + 1]
    assert 'aria-controls="notif-panel"' in bell and "data-go" not in bell
    for widget in ("notif-panel", "notif-close", "notif-status", "notif-list"):
        assert f'id="{widget}"' in html
    assert "async function refreshNotifications()" in js and "api('/notifications')" in js
    assert "function openNotifications()" in js and "function closeNotifications()" in js
    assert ".notif-panel" in css and ".notif-row" in css


def test_always_listening_toggle_uses_the_hub_and_releases_audio():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert '<input type="checkbox" id="wake-toggle">' in html
    assert "const wakeAllowed = me.wake_available && featureAllowed('wake');" in js
    assert "$('wake-row').hidden = !wakeAllowed;" in js
    assert "new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/wake-live`)" in js
    assert "function releaseWakeAudio()" in js
    assert "if (m.text === 'Wake service unavailable')" in js
    start = js.index("async function startWake()")
    assert "stopWake(true);" in js[start:js.index("function onWakeLiveJson", start)]   # a reconnect keeps the answer playing


def test_badge_styles_exist_for_every_filter():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".voice-badge {" in css and ".voice-log {" in css
    for kind in FILTERS:
        assert f".voice-badge.{kind}" in css


def test_app_js_passes_node_check():
    node = shutil.which("node")
    assert node is not None, "node is required for the panel syntax check"
    for name in ("app.js", "orb.js"):
        result = subprocess.run([node, "--check", str(WEB / name)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_remake_has_home_first_and_every_tab_button():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    tabs = re.findall(r'<button data-tab="(\w+)"', html)
    assert tabs == ["home", "chat", "media", "notifications", "code", "owner", "settings"]
    for tab in tabs:
        assert f'id="tab-{tab}"' in html
    # Media has a sidebar button; its Music/Anime/YouTube/Manga sub-tabs sit in the top bar (media-tabs-top)
    for media in ("spotify", "youtube", "anime", "manga"):
        assert f'data-media="{media}"' in html
    for settings in ("general", "voice", "history", "ai", "memory", "privacy", "integrations"):
        assert f'data-settings="{settings}"' in html
    for widget in ("home-approvals", "home-chat", "home-form", "dial", "cmd-input", "toasts", "sp-list", "sp-search", "sp-sections", "sp-playlists-row", "sp-popular", "sp-overview-recent", "sp-top", "sp-recent", "sp-range", "sp-playlist-detail", "sp-playlist-tracks"):
        assert f'id="{widget}"' in html


def test_orb_has_every_voice_state_and_the_js_drives_them():
    # The orb is now the Mercury Three.js orb (web/orb.js); its states come from data-state, which app.js still sets.
    css = (WEB / "style.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    orb = (WEB / "orb.js").read_text(encoding="utf-8")
    for state in ("armed", "listening", "thinking", "speaking"):
        assert f"'{state}'" in js
        assert f"{state}:" in orb.split("EDEN_TO_MERCURY = ")[1].split("};")[0]
    assert "prefers-reduced-motion" in css and "prefers-reduced-motion: reduce" in orb


def test_player_and_dial_use_only_the_new_spotify_endpoints():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for call in ("'/spotify/player'", "'/spotify/control'", "'/spotify/play'", "'/spotify/seek'", "'/spotify/recent'", "'/spotify/search?q='"):
        assert call in js
    assert "/api/spotify/art/" in js and "ART_RE = /^(?:[0-9a-f]{40}|m(?:60|300|640):(?:[0-9a-f]{40}){1,16})$/" in js
    # art references are validated to Spotify's own 40-hex album ids or m<size>:<hex> playlist mosaics
    assert "HOUSEHOLD = ['owner', 'family']" in js


def test_strict_csp_is_respected_by_the_markup_styles_and_script():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    code = "\n".join(line for line in js.splitlines() if not line.lstrip().startswith("//"))
    assert "setAttribute('style'" not in code and "cssText" not in code and "outerHTML" not in code
    assert "http://" not in css and "https://" not in css and "@import" not in css   # nothing remote; the font is self-hosted
    assert "style=" not in html and "<style" not in html


def test_font_is_self_hosted_and_the_panel_csp_allows_only_our_own_fonts():
    assert (WEB / "fonts" / "outfit-latin.woff2").stat().st_size > 10_000
    assert (WEB / "fonts" / "OFL-Outfit.txt").is_file()
    assert "/fonts/outfit-latin.woff2" in (WEB / "style.css").read_text(encoding="utf-8")
    caddy = (ROOT / "admin" / "Caddyfile").read_text(encoding="utf-8")
    assert "font-src 'self';" in caddy and "default-src 'none'" in caddy


def test_replies_are_rendered_as_markdown_from_dom_nodes_only():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for needle in ("function mdInline(", "function mdBlocks(", "el('strong', {}", "el('em', {}", "kind === 'eden'", "renderMd(live.node"):
        assert needle in js
    assert "protocol === 'https:' || u.protocol === 'http:'" in js        # only web links become links
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".msg.eden strong" in css and ".md-h" in css


def test_there_is_no_click_to_talk_and_always_listening_is_on_by_default():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "voice-btn" not in html and "voice-btn" not in js                # no start-voice button
    assert "toggleVoice" not in js and "startVoice" not in js               # nothing in the panel starts a session by hand
    assert "closest('[data-orb]')" not in js                                # the orb is a status light, not a button
    assert not re.search(r"<button[^>]*data-orb", html)
    assert "tap to talk" not in (html + js).lower() and "tap the orb" not in (html + js).lower()
    for gone in ("pill-voice", "pill-wake", "pill-spotify", 'class="pills"'):
        assert gone not in html
    settings = html[html.index('id="tab-settings"'):html.index('id="tab-owner"')]
    assert 'id="wake-toggle"' in settings and 'id="wake-state"' in settings
    assert "pref.get('wake') !== 'off') startWake()" in js                    # default on
    assert "pref.set('wake', on ? 'on' : 'off')" in js                        # the person's choice is remembered
    assert "armResume(wake.ctx)" in js                                        # browsers keep audio paused until a click
    assert "leaving = true;" in js                                            # logout never restarts the microphone


def test_eden_voice_plays_through_one_page_long_context_that_tab_changes_never_touch():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "function outputCtx()" in js and "outCtx.state === 'closed'" in js
    assert "playPcm(ev.data)" in js and "playPcm(ev.data, wake.ctx)" not in js   # not the microphone context that reconnects close
    switch = js[js.index("function switchTab("):js.index("$('tabs').addEventListener")]
    assert "stopPlayback" not in switch and "stopWake" not in switch and "outCtx" not in switch
    release = js[js.index("function releaseWakeAudio()"):js.index("function stopWake(")]
    assert "outCtx" not in release                                              # dropping the mic never closes the speaker


def test_home_has_no_status_pills_and_a_centred_now_playing_card():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    home = html[html.index('id="tab-home"'):html.index('id="tab-chat"')]
    assert "Voice ready" not in home and "Always listening" not in home and "Spotify connected" not in home
    np = home[home.index('class="np"'):home.index('class="widget glass recent"')]
    assert np.index('data-sp="prev"') < np.index('data-sp="toggle"') < np.index('data-sp="next"')
    assert 'class="p-ctrl"' in np and ".np .p-ctrl { justify-content: center;" in css


def test_covers_are_rounded_squares_not_discs_and_the_hero_is_barely_blurred():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "vinyl" not in html and "vinyl" not in css and ".disc" not in css and 'class="hub"' not in html
    cover = next(line for line in css.splitlines() if line.startswith(".cover {"))
    assert "aspect-ratio: 1" in cover and "border-radius: 20px" in cover and "border-radius: 50%" not in cover
    hero = next(line for line in css.splitlines() if line.startswith(".sp-hero::before"))
    blur = int(re.search(r"blur\((\d+)px\)", hero).group(1))
    assert blur <= 12                                                         # it was 46px
    bar_art = next(line for line in css.splitlines() if line.startswith(".bar-art {"))
    assert "border-radius: 50%" not in bar_art


def test_sidebar_mini_player_is_art_and_title_on_top_with_centred_controls_below():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    mini = html[html.index('id="mini"'):html.index('class="who-card"')]
    assert 'class="mini"' in mini and "player" not in mini.split('data-player')[0]   # the .player grid used to override the layout
    assert mini.index('class="mini-top"') < mini.index('class="mini-ctrl"')
    assert mini.index('data-sp="prev"') < mini.index('data-sp="toggle"') < mini.index('data-sp="next"')
    assert ".mini-ctrl { display: flex; align-items: center; justify-content: center;" in css


def test_spotify_tab_has_no_premium_banner_and_connection_card_hides_once_connected():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "Premium" not in html and "open Spotify app" not in html
    assert 'id="sp-connect"' in html
    assert "$('sp-connect').hidden = s.connected && !s.needs_reconnect;" in js
    settings = html[html.index('id="tab-settings"'):html.index('id="tab-owner"')]
    assert 'id="spotify-disconnect"' in settings                             # Disconnect moved here, so it is not lost
    assert 'id="spotify-settings-connect"' in settings                       # ...and Connect comes back right after it
    assert "$('spotify-settings-connect').hidden = !canReconnect;" in js
    assert "$('spotify-settings-connect').addEventListener('click'" in js


def test_settings_profile_builder_supports_names_banners_pfps_and_gifs():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    settings = html[html.index('id="tab-settings"'):html.index('id="tab-owner"')]
    for control in ("profile-banner-preview", "profile-avatar-preview", "profile-display", "profile-preferred",
                    "profile-banner-file", "profile-pfp-file", "profile-remove-banner", "profile-remove-pfp",
                    "profile-save", "profile-login-name"):
        assert f'id="{control}"' in settings
    assert settings.count('accept="image/gif,image/png,image/jpeg,image/webp"') == 2
    assert "GIFs work for both images" in settings
    assert "'/api/profile/media/banner" not in js and "/api/profile/media/${" not in js  # URLs come from the server
    assert "api('/profile', { method: 'POST', body })" in js
    assert "['image/gif', 'image/png', 'image/jpeg', 'image/webp'].includes(file.type)" in js
    assert "file.size > PROFILE_IMAGE_MAX" in js and "PROFILE_IMAGE_MAX = 2 * 1024 * 1024" in js
    assert "me.user.preferred_name || me.user.display_name" in js
    assert "hero.style.setProperty('--profile-banner'" in js
    assert "const profileDraft = { banner: null, pfp: null }" in js
    assert "function paintProfile(resetForm = false)" in js and "paintProfile(true)" in js  # typing is not lost on preview
    assert ".avatar img" in css and '.hero[data-banner="true"]::before' in css
    for control in ("crop-modal", "crop-stage", "crop-canvas", "crop-zoom", "crop-apply", "crop-cancel"):
        assert f'id="{control}"' in html
    assert "function openCrop(" in js and "canvas.toDataURL" in js and "imageSmoothingQuality = 'high'" in js
    assert "if (file.type === 'image/gif')" in js                # a crop would drop the animation
    assert "cropEditor.panX" in js and "touch-action: none" in css


def test_the_panel_is_itself_the_spotify_player():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "sdk.scdn.co/spotify-player.js" in js
    assert "new Spotify.Player({" in js and "name: 'Eden'" in js
    assert "player.connect()" in js and "spPlayer.activateElement()" in js     # browsers need a real gesture for sound
    assert "api('/spotify/sdk-token')" in js and "api('/spotify/device'" in js
    assert "openSpotifyApp" not in js and "open_spotify" not in js             # the desktop/phone app is no longer launched


def test_picking_a_song_plays_it_in_the_panel_after_its_device_registers():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "async function waitForPanelDevice(timeout = 4000)" in js
    assert "if (sp.sdkAllowed) await waitForPanelDevice();" in js
    assert "const d = await api('/spotify/play', { method: 'POST', body });" in js


def test_switching_songs_updates_the_panel_and_video_without_waiting_for_a_stale_poll():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "async function playTarget(body, label, track = null)" in js
    assert "sp.playing = track || null; sp.isPlaying = true;" in js
    assert "sp.pending = { uri: track && track.uri ? track.uri : null, oldUri, at: Date.now() }" in js
    assert "function stalePlayerReply(d)" in js and "return d.playing.uri === sp.pending.oldUri;" in js
    assert "function queuePoll(delay = 0)" in js
    assert "if (sp.busy) queuePoll(250); else pollPlayer();" in js
    assert "queuePoll(900);\n    queuePoll(3500);" in js


def test_layout_fixes_centred_icons_far_right_user_and_no_overlap_or_hover_label():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "button.icon-btn { padding: 0; }" in css and "button.icon-btn.sm {" in css       # arrow centred in its circle
    assert "#dial-open { margin-left: auto; }" in css                                        # user chip hugs the right edge
    assert ".cmd input:not([type=checkbox]):not([type=range]) {" in css                      # search text clears the icon
    assert ".field input:not([type=checkbox]):not([type=range]) { padding-right" in css
    assert "#tabs button:hover .lbl, .shell.collapsed" not in css and "left: calc(100% + 16px)" not in css   # tooltip removed


def test_left_panel_hover_is_violet_with_no_white_wash():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "color: var(--text); background: var(--grad);" in css               # primary buttons are not white-faced
    assert "#tabs button:hover { color: var(--text); background: var(--v-wash);" in css
    assert "#sp-sections button:hover { color: var(--text); background: var(--v-wash);" in css or ".sp-view-switch button.active { background: rgb(var(--c1) / .16);" in css
    assert ".manga-chapter.anime-ep:hover { background: var(--v-wash);" in css


def test_quick_launch_and_command_search_cover_every_panel():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "function tabActions()" in js and "document.querySelectorAll('#tabs button[data-tab]')" in js
    assert "function commands() {\n    const list = tabActions();" in js
    assert "function dialActions() {\n    const list = tabActions();" in js       # the dial follows the sidebar too
    assert "notifications: 'Waiting requests'" in js and "settings: 'Preferences'" in js


def test_home_widgets_customize_and_profile_images_crop_to_fill():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    for widget in ("nowplaying", "chat", "approvals", "alerts", "manga", "todo", "system",
                   "anime-news-schedule", "anime-news-livechart", "anime-tracker"):
        assert f'data-widget="{widget}"' in html
    for node in ("home-customize", "home-catalog", "home-widgets", "home-manga-open", "home-todo-form",
                 "home-status-refresh", "profile-banner-name", "profile-pfp-name"):
        assert f'id="{node}"' in html
    assert "async function homeSetWidget" in js and "api('/home/widgets'" in js
    assert "async function loadTodos" in js and "api('/todos'" in js
    assert "function paintMangaWidget" in js and "mangaPending = { slug }" in js
    assert "async function paintStatusWidget" in js and "api('/health')" in js
    assert ".avatar img { display: block; width: 100%; height: 100%; object-fit: cover; object-position: center;" in css
    assert ".profile-banner-preview img { width: 100%; height: 100%; object-fit: cover; object-position: center; }" in css
    assert ".home-widgets { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));" in css


def test_anime_news_and_tracker_are_separate_home_only_widgets():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    home = html[html.index('id="tab-home"'):html.index('id="tab-chat"')]
    for widget in ("anime-news-schedule", "anime-news-livechart", "anime-tracker"):
        assert f'data-widget="{widget}"' in home
    for control in ("home-anime-schedule-refresh", "home-anime-livechart-refresh", "home-anime-tracker-refresh"):
        assert f'id="{control}"' in home
    assert "/anime/news?force=1" in js and "api('/anime/tracker')" in js
    assert "id === 'anime-news-schedule' || id === 'anime-news-livechart' || id === 'anime-tracker'" in js
    assert "!!me.anime_enabled && featureAllowed('anime') && ['owner', 'family'].includes(me.user.role)" in js
    assert ".anime-news-list, .anime-track-list" in (WEB / "style.css").read_text(encoding="utf-8")


def test_home_widgets_can_be_reordered_and_resized_and_sit_below_the_mobile_face():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert 'id="home-layout"' in html and 'id="home-customize-panel"' in html
    for needle in ("const HOME_SIZES = ['normal', 'wide', 'tall', 'large'];", "function homeMoveWidget(",
                   "function homeSetSize(", "function paintHomeLayout(", "layout: homeLayout"):
        assert needle in js
    assert ".home-widgets [data-size=\"wide\"] { grid-column: span 2; }" in css
    assert ".home-widgets [data-size=\"tall\"] { grid-row: span 2; }" in css
    assert ".home-widgets [data-size=\"large\"] { grid-column: span 2; grid-row: span 2; }" in css
    for needle in ("function homeDragStart(", "function homeDragMove(", "function homeResizeEnd(",
                   "function homeWidgetChrome(", "id=\"home-catalog-search\"",
                   "const key = (text) => text.toLowerCase().replace(/[^a-z0-9]+/g, '');"):
        assert needle in js or needle in html
    mobile = css[css.index("@media (max-width: 820px) {"):css.index("/* Short screens")]
    assert ".home-widgets { padding-bottom: 28px; }" in mobile
    assert "min-height: calc(100dvh - max(10px, env(safe-area-inset-bottom, 0px)) - 88px)" in mobile
    assert "home-widgets { display: none; }" not in mobile


def test_update_available_changes_the_idle_orb_state():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "updateOrb = d.update_available === true ? 'update_available' : '';" in js
    assert "if (updateOrb) return updateOrb;" in js
    assert "if (state === 'update_available') return 'An Eden update is available';" in js


def test_manga_reader_is_continuous_and_has_adjustable_auto_scroll():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    for control in ("manga-auto-toggle", "manga-auto-speed"):
        assert f'id="{control}"' in html
    assert 'type="number" min="1" max="200"' in html
    assert ".manga-pages { display: flex; flex-direction: column; gap: 0;" in css
    assert ".manga-page { display: block; width: min(100%, 980px); height: auto; border-radius: 0; border: 0;" in css
    assert "overflow-y: auto; overscroll-behavior: contain;" in css[css.index(".manga-pages {"):css.index(".manga-page {")]
    assert "const reader = $('manga-reader'), box = $('manga-pages');" in js
    assert "$('manga-pages').scrollTop = 0;" in js
    for needle in ("function mangaAutoToggle(", "function mangaAutoStop(", "function mangaAutoTick(",
                   "requestAnimationFrame(mangaAutoTick)", "if (parent === 'media' && media === 'manga') loadManga(); else mangaAutoStop();"):
        assert needle in js
    assert "mangaAutoStop();" in js[js.index("async function mangaRead("):js.index("function loadManga()")]


def test_code_harness_tab_is_neutral_and_cli_shaped():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert '<button data-tab="code" id="code-tab" hidden data-tip="Code">' in html
    tab = html[html.index('id="tab-code"'):html.index('id="tab-settings"')]
    for control in ("code-status", "code-output", "code-jobs", "code-form", "code-prompt", "code-pass", "code-send", "code-cancel"):
        assert f'id="{control}"' in tab
    assert 'id="code-pass" class="code-pass" type="password"' in tab
    assert "<strong>Eden Code</strong>" in tab and "Model: Eden" in tab
    for banned in ("Claude", "OpenAI", "Gemini", "OpenCode", "Groq", "OpenRouter"):
        assert banned not in tab
    assert "$('code-tab').hidden = !me.code_enabled" in js
    assert "if (parent === 'code') loadCode(); else stopCodePoll();" in js
    assert "api('/code/run', { method: 'POST', body: { prompt, passphrase } })" in js
    assert "textContent: String(text)" in js
    code = "\n".join(line for line in js.splitlines() if not line.lstrip().startswith("//"))
    assert "innerHTML" not in code and "insertAdjacentHTML" not in code
    assert ".code-output {" in css and ".code-form {" in css and "code: 'M8 5l-6 7 6 7M16 5l6 7-6 7M14 3l-4 18'," in js


def test_manga_recents_continue_button_and_settings_account_are_wired():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    tab = html[html.index('id="tab-manga"'):html.index('id="tab-settings"')]
    settings = html[html.index('id="tab-settings"'):html.index('id="tab-owner"')]
    for control in ("manga-tab-badge", "manga-recent-read", "manga-recent-read-row", "manga-continue-btn"):
        assert f'id="{control}"' in html
    for control in ("manga-account", "manga-login-form", "manga-import-btn", "manga-signout-btn"):
        assert f'id="{control}"' in settings
    assert 'id="manga-account"' not in tab
    assert "mangaHistory = []" in js and "api('/manga/history')" in js
    assert "function mangaNoteRead(" in js and "function mangaPaintContinue(" in js
    assert "function mangaPaintRecentRead(" in js and "function mangaLoadAccount(" in js
    assert "if (parent === 'settings' && setting === 'integrations') mangaLoadAccount();" in js
    assert "mangaPaintNewBadge(d.total_new || 0)" in js and "mangaPaintNewBadge(d.updated || 0)" not in js
    for badge in ("manga-new-badge", "manga-tab-badge"):
        assert f"'{badge}'" in js
    seen = js.index("api('/manga/seen'")
    assert seen > js.index("async function mangaRead(") and seen < js.index("function loadManga()")
    for needle in (".manga-recent-row {", ".manga-history-item {", ".manga-chapter-num {",
                   ".manga-item-meta {", ".manga-cover.anime-detail-art { position: relative; inset: auto; z-index: 1;"):
        assert needle in css


def test_no_white_line_artifacts_across_panels_and_search_fields():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "--line: rgb(var(--c1) / .10);" in css
    assert "--line-strong: rgb(var(--c1) / .18);" in css
    assert "inset 0 1px 0 rgba(255,255,255," not in css
    assert ":focus-visible { outline: 2px solid var(--v1); outline-offset: 2px; }" in css
    button = next(line for line in css.splitlines() if line.startswith("button {"))
    assert "border: 1px solid var(--line-strong);" in button
    assert "box-shadow: 0 6px 22px rgb(var(--c2) / .35); }" in button
    assert "button.glass-btn { background: linear-gradient(180deg, var(--glass-1), var(--glass-2)); border-color: var(--line); box-shadow: none; }" in css
    assert "button.icon-btn:not(.ghost):not(.glass-btn) { border-color: var(--line-strong); box-shadow: none; }" in css
    for selector in ("#tabs button.active .ico", "#tabs button:hover .ico"):
        line = next(line for line in css.splitlines() if line.startswith(selector))
        assert "--v-soft" not in line and "drop-shadow" not in line
    for selector in (".cmd > .ico {", ".cmd .hint {", ".sp-search > .ico {", ".compose > .ico {"):
        line = next(line for line in css.splitlines() if line.startswith(selector))
        assert "top: 50%" in line and "translateY(-50%)" in line
    assert ".cmd-item:focus { outline: none; }" in css
    assert ".cmd-item:focus-visible { outline: 2px solid var(--v1); outline-offset: 1px; }" in css
    assert "rgba(255,255,255,.06) 33.5%" not in css
    assert "color: #fff; background: var(--grad)" not in css
    assert ".dial-row .ico { color: var(--v1);" in css


def test_mobile_home_time_greeting_and_listening_hint_are_compact():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".face-clock time { font-size: clamp(36px, min(13vw, 8dvh), 72px);" in css
    assert ".face-clock span { font-size: 13px; }" in css
    assert ".hero-text h1 { font-size: clamp(20px, 5vw, 26px); }" in css
    assert ".hero-text p { font-size: 13px; line-height: 1.35; max-width: 24rem; }" in css
    assert ".face-clock time { font-size: 36px; }" in css       # short landscape screens shrink again


def test_mobile_hides_scrollbars_without_disabling_scrolling():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    mobile = css[css.index("@media (max-width: 820px) {"):css.index("/* Short screens")]
    assert ".stage, .sp-scroll, .log, .voice-log, .tracks, .mini-log, .cmd-list, .dial-wrap, body:not(.in-app) { scrollbar-width: none; }" in mobile
    assert ".stage::-webkit-scrollbar" in mobile and "{ display: none; }" in mobile
    assert ".stage { flex: 1; min-height: 0; overflow-y: auto;" in css   # hiding the bar must not stop scrolling


def test_orb_is_the_mercury_three_orb_and_loads_under_the_strict_csp():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    orb = (WEB / "orb.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    # Same-origin scripts only, in order (three, then the orb, then the app); the library is vendored, never a CDN.
    order = [html.index(f'<script src="{src}" defer></script>') for src in ("/vendor/three.min.js", "/orb.js", "/app.js")]
    assert order == sorted(order)
    assert (WEB / "vendor" / "three.min.js").stat().st_size > 100_000 and (WEB / "vendor" / "three.LICENSE.txt").is_file()
    remote = orb.replace("http://www.w3.org/2000/svg", "")                         # the SVG namespace is an identifier, not a request
    assert "http://" not in remote and "https://" not in remote
    code = "\n".join(line for line in orb.splitlines() if not line.lstrip().startswith("//"))
    assert "innerHTML" not in code and "insertAdjacentHTML" not in code and "setAttribute('style'" not in code and "cssText" not in code
    # Particles, stars, halo, shell shader and a louder speaking state are all there.
    for needle in ("THREE.ShaderMaterial", "THREE.Sprite(", "N = 300", "400 * 3", "speaking: [1.7, 0.14, 0.3"):
        assert needle in orb
    assert ".orb-canvas" in css and ".orb:not(.live)" in css                      # canvas placement and the no-WebGL fallback
    assert "className: 'sparks'" not in js and "className: 'swirl'" not in js    # the old CSS orb is gone


def test_spotify_page_has_every_section_and_a_player_bar():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for sec in ("discover", "search", "playlists", "top", "recent"):
        assert f'data-sec="{sec}"' in html
    assert 'id="sp-sections"' in html and 'class="sp-view-switch"' in html
    assert 'class="sp-hero"' in html and 'data-act="play-top"' in html
    assert 'class="sp-bar"' in html and 'id="sp-playlist-detail"' in html
    for call in ("'/spotify/playlists'", "'/spotify/top?range='", "'/spotify/playlist/'", "function openPlaylist(", "function loadPlaylistTracks("):
        assert call in js


def test_motion_shares_curves_animates_exits_and_respects_reduced_motion():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for token in ("--ease-out:", "--ease-in:", "--ease-pop:", "--t-fast:", "--t-med:", "--t-slow:", "--t-leave:"):
        assert token in css
    # Entrances use fill-mode "backwards": a finished animation must not pin opacity/transform, or the toast fade-out
    # and the dial's selected-row highlight (which both set those) are overridden.
    for start in (".msg { animation: msg-in", ".tab { animation: tab-in", ".toast { animation: toast-in",
                  ".dial-row { animation: rise", ".cmd-list { transform-origin", ".npf { animation: npf-in"):
        line = next(line for line in css.splitlines() if line.startswith(start))
        assert "backwards" in line and "both" not in line
    for exit_rule in (".cmd-list.is-leaving", ".dial-wrap.is-leaving", ".npf.is-leaving", ".toast.out { animation: toast-out"):
        assert exit_rule in css
    assert ".msg.still { animation: none; }" in css
    assert "::view-transition" not in css          # tabs fade in; no page-wide transition re-rendering every blurred card
    # Reduced motion: blanket rule exists (kept near end; modal styles may follow in append-only edits).
    assert "animation-duration: .001ms !important" in css and "prefers-reduced-motion: reduce" in css
    assert "function hideAnimated(" in js and "function showAnimated(" in js
    assert "if (reducedMotion()) { node.hidden = true;" in js
    for call in ("hideAnimated($('cmd-list'))", "hideAnimated(wrap, () => wrap.replaceChildren())", "hideAnimated(box); dropVideo()",
                 "showAnimated(wrap); dialFocus(0)", "showAnimated(box); paintPlayer()"):
        assert call in js
    # Tabs switch instantly (a short CSS fade-in only); there is no view transition any more.
    assert "function switchTab(name, animate = false)" in js and "startViewTransition" not in js
    assert "switchTab('anime');" in js and "switchTab('chat'); sendChat(q);" in js
    # Chat: history and messages already on Home do not replay; Home is updated in place rather than rebuilt.
    assert "function addMsg(kind, text, still = false)" in js and "m.content, true));" in js
    assert "const mirrorNodes = new WeakMap();" in js and "box.replaceChildren(...msgs.map" not in js
    # Toasts leave with their own height so the stack closes the gap; no inline style attributes appear in the markup.
    assert "t.style.setProperty('--h', t.offsetHeight + 'px')" in js
    assert "style=" not in (WEB / "index.html").read_text(encoding="utf-8")


def test_chat_box_has_plus_attach_menu_inside_it_next_to_send():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    # Chat box now has id="chat-box" for drag-drop, plus attach-menu inside
    box = html.split('<div class="chat-box" id="chat-box">', 1)[1].split("</form>", 1)[0]
    assert box.index('id="chat-input"') < box.index('id="attach-btn"') < box.index('type="submit"')
    for kind in ("document", "image", "file"):
        assert f'data-attach="{kind}"' in box and f'id="attach-{kind}"' in box
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "attachments: files" in js and "innerHTML" not in js.split("// ---------- attachments", 1)[1].split("// ---------- memory", 1)[0]


def test_alerts_can_be_ignored_snoozed_or_sent_to_the_host_repairer():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    for node in ("approval-alerts-wrap", "approval-alerts", "approval-alerts-count"):
        assert f'id="{node}"' in html
    for call in ("async function setAlertState", "async function queueRepair", "function paintApprovalsAlerts",
                 "api(`/alerts/${encodeURIComponent(id)}/state`", "api('/repair'", "Remind 1h", "Remind 4h"):
        assert call in js
    assert ".alert-actions" in css and ".approval-alerts" in css


def test_colour_themes_are_css_variables_with_a_picker_in_settings():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    orb = (WEB / "orb.js").read_text(encoding="utf-8")
    # Every accent in the stylesheet comes from variables, so a theme only redefines them (violet stays the default).
    assert "rgba(168,85,247" not in css and "rgba(124,58,237" not in css
    for theme in ("blue", "green", "red", "orange"):
        assert f'html[data-theme="{theme}"]' in css
        assert f'data-theme-pick="{theme}"' in html
    assert 'data-theme-pick="violet"' in html and 'id="theme-grid"' in html
    general = html[html.index('data-settings-pane="general"'):html.index('data-settings-pane="voice"')]
    assert 'id="theme-grid"' in general
    # Saved in this browser, applied before the rest of the script runs, announced to the orb.
    assert "localStorage.setItem('eden.theme', t)" in js and "applyTheme(savedTheme(), false);" in js
    assert "window.dispatchEvent(new Event('eden-theme'))" in js
    assert "addEventListener('eden-theme'" in orb and "--orb-main" in orb


def test_icon_buttons_use_themed_tooltips_not_the_white_browser_ones():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert " title=" not in html.replace("<title>", "").replace("</title>", "")   # a title attribute is the white system box
    assert "$('bell').title" not in js and "$('bell').dataset.tip" in js
    assert "card.title =" not in js and "b.title = ep.title" not in js
    assert "[data-tip]::after" in css and 'data-tip="No new notifications"' in html


def test_escape_is_a_back_button_that_leaves_popups_and_fields_alone():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "window.addEventListener('keydown'" in js and "}, true);" in js          # capture phase: sees the page before popups close
    handler = js[js.index("// Capture phase: this looks at the page"):js.index("// ---------- Media: YouTube search")]
    for popup in ("attach-menu", "crop-modal", "notif-panel", "npfull", "dial"):
        assert popup in js[js.index("const POPUPS"):js.index("function stepBackInPage")]
    assert "a.blur(); return;" in handler and "goBack();" in handler
    back = js[js.index("function stepBackInPage()"):js.index("// Capture phase: this looks at the page")]
    for button in ("yt-close", "anime-close", "anime-back", "manga-top-back", "sp-playlist-back"):
        assert f"'{button}'" in back
    assert "navStack.pop()" in back and "switchTab('home')" in back
    switch = js[js.index("function switchTab("):js.index("$('tabs').addEventListener")]
    assert "navPush($('app').dataset.view)" in switch


def test_every_element_id_the_panel_js_looks_up_exists_in_the_html():
    # A missing id makes $('x') return null; a null at startup (e.g. $('x').addEventListener) aborts the
    # rest of app.js, so the whole panel dies. Ids that JS builds itself are listed as dynamic.
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    in_html = set(re.findall(r'\bid="([^"]+)"', html))
    used = set(re.findall(r"""(?:\$|getElementById)\(\s*['"]([A-Za-z0-9_\-]+)['"]\s*\)""", js))
    dynamic = {"modal-serial-key", "modal-serial-msg"}   # built by JS inside the serial-key pop-up
    assert used - in_html - dynamic == set()


def test_media_views_are_routed_from_the_top_bar_without_a_sidebar_button():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "spotify: 'media', youtube: 'media', anime: 'media', manga: 'media'" in js
    body = js[js.index("function switchTab("):js.index("$('tabs').addEventListener")]
    assert "#media-tabs-top button[data-media=" in body
    for needle in ("showMedia(wanted)", "refreshSpotify(); spOpen();", "loadYouTube(); else closeYouTube();",
                   "loadAnime(); else closeAnimePlayer();", "loadManga(); else mangaAutoStop();"):
        assert needle in body
    # Every data-go target that is a media view must be reachable through a top-bar button.
    for go in re.findall(r'data-go="(spotify|youtube|anime|manga)"', html):
        assert f'data-media="{go}"' in html
    # The video offset / skip-point controls that app.js binds at startup are present.
    for control in ("npf-sync", "npf-offset", "npf-cues-toggle", "npf-cue-editor", "cue-at", "cue-to", "cue-add", "cue-list"):
        assert f'id="{control}"' in html


def test_panel_never_double_encodes_request_bodies():
    # api() already runs JSON.stringify on `body`; passing a string would send a JSON string the server rejects.
    assert "body: JSON.stringify(" not in (WEB / "app.js").read_text(encoding="utf-8")
