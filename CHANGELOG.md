# Changelog

This is the first versioned changelog for PooperScooper, covering about Oct 14–Nov 15, 2026.

## Unreleased

## v2.11.2 — 2026-12-29

**PooperScooper v2.11.2 🐶💩**

### Changes
- Confessions now accept MP4, MOV, and WebM videos up to 25 MB on /confess and the Submit a confession! form.

### Background
- Uploads are checked to make sure they're real images or videos, and videos are rebuilt without metadata.

## v2.11.1 — 2026-12-29

**PooperScooper v2.11.1 🐶💩**

### Changes
- /predict now posts a teaser in #general the first time someone locks in a prediction, naming them and showing how many have joined without revealing the prediction.
- PooperScooper's status now says "Learning the Slytherin ropes with Malfoid 🐍".

## v2.11.0 — 2026-12-28

**PooperScooper v2.11.0 🐶💩**

### Changes
- /confess posts an anonymous confession to #confessions from its required text, with an optional image or GIF. The Submit a confession! button opens a form that also allows image-only posts.
- No more censorship: confessions are posted as written, without word or profanity filters.
- True privacy: confessions stay with PooperScooper instead of being handed to the owners of an outside bot, and PooperScooper doesn't save who wrote them.
- The newest #confessions post has buttons to submit a confession, submit a poll, or reply.
- Submit a poll! creates an anonymous 24-hour poll with anonymous voting, and results show when the poll ends.
- Reply posts an anonymous reply in a public reply thread for that confession.

### Background
- Re-uploads submitted images anonymously and strips metadata from still images.
- Saves poll votes privately so each person gets only one vote.
- Supports isolated testing on the Pooperscooper Support test server.
- Added owner-only !confessadmin for managing the confessions feature.

## v2.10.8 — 2026-12-28

**PooperScooper v2.10.8 🐶💩**

### Changes
- New /predict: lock in one 2027 prediction for the MTS 2027 Predictions Time Capsule before Dec 31, 2026 at 11:59 PM PT. Run it again before the cutoff to update yours, or with no text to see what you locked in.
- On Jan 1, 2027 at 12:00 PM PT, PooperScooper posts a predictions board image in #general with everyone's predictions and Discord profile pictures, and posts it again on Dec 27, 2027 at 6:00 PM PT so we can see who called it.

### Background
- Predictions are stored in data/predictions_2027.sqlite3, one per member, keyed to the MTS server; /predict used outside MTS or in DMs is declined privately.
- Owner-only !predictadmin shows capsule status and can preview or manually post either reveal.

## v2.10.6 — 2026-12-23

**PooperScooper v2.10.6 🐶💩**

### Changes
- @mention replies are less repetitive: shorter replies come up more often, the bot avoids reusing the same profile facts back to back, and recent chat older than an hour is ignored.
- @mention replies now use refreshed MTS member profiles and server lore.
- Drinking jokes in @mention replies skip members who don't want them, and drinking lore only shows up when a drinking joke is on.
- Maple's and Miyako's running gags show up only occasionally in @mention replies, and Wolfy's Malfoyd fact only appears during the Malfoyd bit.

### Background
- Mention context reads explicit profile fact lists plus server_gag, malfoyd_only_facts, no_drinking_roll, and drinking_only lore flags, and stays compatible with the older file format.
- The Malfoyd decision is made before the mention context is built, so Malfoyd-only facts follow the final decision.
- The offline replay script now mirrors the live length odds and drinking and Malfoyd guards.

## v2.10.5 — 2026-12-22

**PooperScooper v2.10.5 🐶💩**

### Changes
- /play now plays the link you meant even if you typed !play or /play in front of it. Before, that made the bot search Spotify for the whole text and play the wrong song.

### Background
- /play and its suggestions strip a leading !play or /play, and a stray ! or / directly before a link. Searches that really start with !, like !Hero, are unchanged.

## v2.10.4 — 2026-12-22

**PooperScooper v2.10.4 🐶💩**

### Changes
- Music now retries a song that YouTube refuses with an HTTP 403 error, up to twice, even when the error reaches the bot just after the song stops. Before, that timing could make the retry get skipped and playback just end.

### Background
- The retry now waits briefly for a late 403 after an early track failure, retries a recorded 403 when the end reason is finished, and can replay the failed song if a matching 403 arrives within 5 seconds and nothing new has started.
- Added INFO logs showing the track end reason and whether a 403 was recorded at each retry decision.

## v2.10.3 — 2026-12-22

**PooperScooper v2.10.3 🐶💩**

### Changes
- Mention replies now keep the Malfoyd bit going while people are still playing along, even when a reply doesn't name Malfoid, and they avoid reusing the bot's own recent comeback phrases.
- New Malfoyd lore: Malfoid is a she, she has already stolen PooperScooper's profile picture, and the bot is terrified of what she'll do next.
- PooperScooper no longer brings up Malfoyd just because its own earlier replies mentioned her, and the random Malfoyd paranoia chance is lower.
- When replying to members, the bot rotates through their profile facts instead of always bringing up the same one.
- On December 26 at 10 AM PT, the bot's profile picture switches to the Malfoid picture without Christmas hats.

### Background
- Added the Malfoid avatar files used for the December 26 profile picture switch.

## v2.10.2 — 2026-12-22

**PooperScooper v2.10.2 🐶💩**

### Changes
- Fixed a removed party reaction emoji that was causing failed reactions on announcement posts.
- Music now retries a song up to twice when YouTube rejects it with a temporary 403 error, instead of skipping it.

## v2.10.1 — 2026-12-20

**PooperScooper v2.10.1 🐶💩**

### Changes
- MOSS-Image SFT now uses ComfyUI's built-in prompt upsampler, so short prompts get expanded into a detailed scene caption before generating.
- /imagegen generate adds MOSS-Image SFT (plain-English prompts, detailed backgrounds and text), Anima-Gem-2.9B v3 (pure 2D Pixiv-style anime, tags + natural language) and Anima-2.9B Turbo 1.1 (fast 8-step anime, tags + natural language).
- /imagegen edit adds Anima Ref Adapter v2 for restaging anime characters from a reference image while keeping the pure 2D anime style.
- /imagegen edit now has a required model picker (before instruction) with Krea 2 General listed first, choosing between four edit models:
  - Krea 2 General V2 (objects, scenes, outfits, restyles — powered by Krea 2 Efficient Edit for faster local edits that keep untouched pixels steady)
  - Krea 2 Identity (people & likeness)
  - FLUX 3 Klein INT8 (fast general editing)
  - Qwen-Image 2.1 Turbo (text edits, restorations, and native transparent PNG cutouts)

### Background
- Added new ComfyUI anime weights and the ComfyUI-Anima-Ref-Adapter node; MOSS-Image SFT uses the OPD Fast-12 LoRA (12 steps) for speed. Existing models unchanged.
- Added a hard <= 2 MP output cap and LoRA-stacking safety guard on Krea 2 edit workflows (never stacking Identity + General V2 at 1.0), plus graceful missing-LoRA checks.
- Preserved the RGBA alpha channel on Qwen-Image 2.1 Turbo edit outputs for transparent cutouts, with ephemeral upload/output cleanup across all edit models.
- Upgraded local ComfyUI to v0.49.3 and bench-tested comfyui-krea2-efficient-edit and comfyui-krea2edit-advanced in staging.

## v2.9.36 — 2026-12-19

**PooperScooper v2.9.36 🐶💩**

### Changes
- Replying to any PooperScooper message (a Malfoyd post, a Pooper Claus post, a stats card, anything it posted) with Discord's Reply button now gets you a PooperScooper response, even without typing @PooperScooper. Before, that only worked when replying to one of its earlier chat replies. When you reply to something with an embed, PooperScooper can now see the embed's text too.
- Replying to a PooperScooper message with a command (like !status) just runs the command and no longer also triggers a chat reply.

### Behind the scenes
- PooperScooper's reply trigger now ignores Discord system-message authors, alongside the existing checks for bots, webhooks, itself, forwards and cross-channel replies; added unit tests for these cases.

## v2.9.35 — 2026-12-19

**PooperScooper v2.9.35 🐶💩**

### Changes
- Malfoyd of the day rerolls now loop: after the last pick, Reroll wraps back around to the first pick and keeps cycling. Broken picks are skipped along the way. If no other pick in today's queue works, the current post stays up and the reroller gets a private note.
- The 5-rerolls-per-day limit is gone, so anyone can reroll Malfoyd of the day as many times as they want. The button now just says 🎲 Reroll with no "left" count.

## v2.9.34 — 2026-12-18

**PooperScooper v2.9.34 🐶💩**

### Changes
- When you @mention PooperScooper, it sometimes gets paranoid that Malfoyd is sneaking around to steal or replace its profile picture, and works a funny, suspicious, protective bit about its German shepherd face into the reply. This happens about 12% of the time, and always when you (or the recent chat around you) mention Malfoyd, malfoid, pfps, profile pictures, or avatars.

## v2.9.33 — 2026-12-18

**PooperScooper v2.9.33 🐶💩**

### Changes
- /imagegen generate has a new optional count option (1-4, default 1) that makes several images in one go and posts them together as one gallery card; on those cards, Regenerate (🔁) and Edit (✏️) ask which image (#1-#4) you want to change.
- Right-click any message, choose Apps > Add to Quotes, and it gets posted to #quotes as a quote card image plus a searchable embed with the original text and a Jump to message link; anyone can quote any message, and a message that was already quoted won't be posted twice.

## v2.9.32 — 2026-12-15

**PooperScooper v2.9.32 🐶💩**

### Changes
- Image generation no longer fails with "Some error occurred while image generation" after you use Edit and Regenerate and switch to a different model; the finished image now shows up with its buttons as normal.

## v2.9.31 — 2026-12-14

**PooperScooper v2.9.31 🐶💩**

### Background
- Fixed a rare timing glitch in emoji downloads (emoji cache timeout no longer overshoots its cap).

## v2.9.30 — 2026-12-13

**PooperScooper v2.9.30 🐶💩**

### Changes
- Replying to one of PooperScooper's @mention replies now keeps the conversation going, even if you turn the reply ping off.

## v2.9.29 — 2026-12-13

**PooperScooper v2.9.29 🐶💩**

### Changes
- PooperScooper's @mention replies now know the MTS crew and server lore, so roasts land on real running jokes instead of generic ones.

### Background
- The bot now tracks daily token usage for mention replies.

## v2.9.28 — 2026-12-12

**PooperScooper v2.9.28 🐶💩**

### Changes
- PooperScooper's @mention replies are less angry and mix in playful, smug, goofy and happy-drunk moods.
- Hand him a drink and he loves it.
- Replies now vary between 1 and 3 sentences.

## v2.9.27 — 2026-12-12

**PooperScooper v2.9.27 🐶💩**

### Changes
- Image posts now show a longer prompt preview of up to 300 characters, in a small quoted line under the image.
- The "newest" quality tag is now left out of the prompt preview.

## v2.9.26 — 2026-12-12

**PooperScooper v2.9.26 🐶💩**

### Changes
- Image posts got a cleaner look: the image comes first, with no box around it, followed by a small gray line saying who requested it and which model made it.
- The prompt under each image is now a short preview of up to 160 characters, with the quality filler tags like masterpiece and best quality left out.
- The buttons under image posts are now icons: 🔁 Regenerate, ✏️ Edit and Regenerate, ⚙️ Settings, 💡 Tips, 🗑️ Delete.
- Tap ⚙️ Settings to see the full prompt, plus the seed, image size, and generation time.
- The weekly MTS image posts no longer show the job title and caption above each image.

## v2.9.25 — 2026-12-12

**PooperScooper v2.9.25 🐶💩**

### Changes
- @PooperScooper replies now come from one shared pool of 100 a day for everyone, resetting at midnight PT, instead of 5 per person.
- When the pool runs dry, @PooperScooper goes to sleep and answers with a cranky goodnight line the first time you @ him, then just reacts with 💤 until midnight.

### Background
- @mention usage storage changed from a per-person count to a daily shared count in data/mention_usage.json.

## v2.9.24 — 2026-12-12

**PooperScooper v2.9.24 🐶💩**

### New stuff
- @PooperScooper now fires back a quick, spicy one-liner when you @ him. Only a typed @ counts, not a ping from replying to one of his messages.
- Each person gets 5 @PooperScooper replies per day, resetting at midnight PT. This is separate from the /grok limit.
- For serious or factual questions he gives a short funny answer and points you to /grok.
- If he can't answer, or you've hit the daily limit, or you don't have access, he reacts with an emoji instead of replying.

### Background
- @mention replies are powered by Gemini Flash-Lite.
- Daily @mention usage is stored in data/mention_usage.json.

## v2.9.23 — 2026-12-12

**PooperScooper v2.9.23 🐶💩**

### Image generation
- The buttons on image cards now stay active for 1 hour instead of 15 minutes.
- When the buttons expire, every button on the card grays out, including 💡 Tips.

## v2.9.22 — 2026-12-11

**PooperScooper v2.9.22 🐶💩**

### Image generation
- Image results now come as a card with the model name and a color stripe, and long prompts get a Show full prompt button that opens the whole prompt in place.
- Every image card has a 💡 Tips button with short prompt tips written for that specific model.
- The default model is now One Obsession Anima, which follows plain English prompts, instead of WAI Illustrious.
- Model picker labels now say whether a model likes tags (tags) or plain English (plain English).
- The bottom of each image card shows the seed, the image size, and how long it took.
- See prompt details is now called Settings and shows the same details as before.

### Background
- Every generation now logs its full settings (seed, size, steps, CFG, sampler, scheduler, negative prompt) for admins.

## v2.9.21 — 2026-12-10

**PooperScooper v2.9.21 🐶💩**

### New stuff
- !play, /play, and Play in voice now take Flow Music playlist and song links (flowmusic.app).
- Flow Music playlists queue every song in order, and the confirmation shows the playlist name and how many songs were added.
- The now-playing card for Flow Music songs shows the song title, artist, and cover art.

### Background
- Playlist tracks come from Flow Music's public site data, which is unofficial and could change.

## v2.9.20 — 2026-12-09

**PooperScooper v2.9.20 🐶💩**

### New stuff
- New right-click option: right-click or long-press a message, then Apps > Play in voice. It queues the first YouTube, Spotify, or SoundCloud link, or the first uploaded audio file, in that message.
- Play in voice replies are private, so only you see them ("Queued: song name", or a note to join a voice channel first or that nothing playable was found).
- In MTS, the now-playing card for Play in voice always goes to bot-spam, just like !play. In other servers it posts where you used it.

## v2.9.19 — 2026-12-07

**PooperScooper v2.9.19 🐶💩**

### New stuff
- Holiday update

### Background
- Behind-the-scenes admin tooling

## v2.9.18 — 2026-12-07

**PooperScooper v2.9.18 🐶💩**

### New stuff
- The music queue now moves to the next song right away, instead of pausing for up to about 20 seconds between songs.

### Background
- Queued tracks that finish are recognized immediately, even when Lavalink sends a re-encoded end event, so the queue no longer waits on the backup timer.

## v2.9.17 — 2026-12-06

**PooperScooper v2.9.17 🐶💩**

### New stuff
- Holiday update

## v2.9.16 — 2026-12-06

**PooperScooper v2.9.16 🐶💩**

### New stuff
- Image replies can no longer ping everyone or roles.
- PalWorld scheduled restarts now actually relaunch a dead server.

### Background
- Stability and cleanup: cog reloads no longer leave duplicate background loops, ComfyUI work no longer blocks the bot, and shared helpers, imports, and unused code were cleaned up.

## v2.9.15 — 2026-12-06

**PooperScooper v2.9.15 🐶💩**

### New stuff
- Word filter tweak

## v2.9.14 — 2026-12-04

**PooperScooper v2.9.14 🐶💩**

### New stuff
- 🎵 `/play` now takes Google Flow Music song links and shows the real song title.

## v2.9.13 — 2026-12-04

**PooperScooper v2.9.13 🐶💩**

### New stuff
- 🎅 Something festive is coming to MTS. Pooper Claus is in town.

### Background
- Seasonal holiday prep.

## v2.9.12 — 2026-12-02

**PooperScooper v2.9.12 🐶💩**
*Everything since v2.8.7, aka the turkey stampede, radio, and the bot's been watching you update*

**New features**
- 📻 `/radio`: 71 stations in 17 categories, which you flip from the card's dropdowns.
- 🎵 `/play`: suggests songs as you type. `!play` still works.
- 📊 Weekly and all-time stat tracking and cards (admins only for now).

**Fixes**
- 🛠️ Music recovers from hiccups, skips broken songs, and stops fighting itself.
- 🖼️ Image gen recovers instead of stalling.
- 🎂 Birthday announcements keep going if one send fails.
- 🎱 Bingo cards no longer trip over each other.
- 🦃 Turkey recaps stay under Discord's length limit.
- 📻 Radio buttons keep working after the song title refreshes.

**Background**
- Weekly stats now track messages, reacts, voice time, and typed custom emojis.
- `!status` is a public health card, and `!about` is back.
- Retired `/radio start`, `/radio stop`, and `/lyrics`. Use Stop or `!stop` to turn the radio off.
- Optional diagnose-only error-alert webhook for the owner (empty config means it stays off).

## v2.9.11 — 2026-12-01

### New stuff

- Expanded the `/radio` dial from 6 genres and 37 stations to **17 categories and 71 stations**—now covering Country, Classical, Anime, K-pop, Latino, Phonk, Lounge, Relaxation, Indie/Alternative, Progressive House, and Progressive Rock & Metal, so everyone from drift-phonk enjoyers to Mozart purists gets a preset.
- Gave Indie/Alternative its own home outside Rock & Metal (moving SomaFM Indie Pop Rocks!, 1.FM Alternative Rock, and 181.FM The Buzz) and spun SomaFM The Trip out of Electronic & Dance into Progressive House.
- Note: `/radio` needs a command sync (`!sync_commands`) before Discord shows the new 17 category choices in the slash command UI.

### Background

- Updated `RADIO_CATEGORIES` in `cogs/music.py` to the 17-category tuple (`Hip Hop & R&B`, `Pop & Top 40`, `Rock & Metal`, `Indie/Alternative`, `Electronic & Dance`, `Progressive House`, `Progressive Rock & Metal`, `Chill & Lo-fi`, `Lounge`, `Relaxation`, `Country`, `Classical`, `Anime`, `K-pop`, `Latino`, `Phonk`, `Eclectic`).
- Both `/radio`'s `category` choices and `NowPlayingView`'s `np_radio_category` select (`17` options, within Discord's 25-option cap) are driven directly from `RADIO_CATEGORIES`; `DEFAULT_RADIO_STATIONS` remains unchanged for fallback configs.
- MTS (`server_configs/932057681307512922.json`) and Support (`server_configs/1045144253627637830.json`) now carry 71 stations across all 17 categories, including the 4 category moves.
- Verified `fetch_radio_song_title()` and the radio title updater safely treat streams without ICY/API titles (such as IMER stations) as `None` without wiping or breaking the now-playing card.
- Updated radio, SomaFM metadata, and version test suites to match 17 categories, 71 stations (20 SomaFM stations), and `2.9.11`.

## v2.9.10 — 2026-11-30

### New stuff

- Fixed the `/radio` tuner ghosting you—the dropdowns looked alive after a song-title refresh, but the bot had already hung up on the card—and SomaFM cards/logs now show the station name instead of `"http://somafm.com"`.

### Background

- Fixed the `discord.py` `ViewStore` unregister bug (`cogs/music.py`): `Music._apply_radio_title_update()` previously called `message.edit(view=new)` (storing `new` under `(message_id, (component_type, custom_id))`) and then `_release_np_view()`, which called `old.stop()` -> `ViewStore.remove_view(old)` and popped the shared `(component_type, custom_id)` keys belonging to `new`, leaving every button and dropdown on the card deaf with zero callback logs.
- Extracted a shared `Music._edit_np_card()` helper (used by `_refresh_card`, `_refresh_live_card`, `present_now_playing`, and `_apply_radio_title_update`) that releases the superseded view *before* `message.edit(view=new)`, restores a live fallback view on `discord.HTTPException` so a failed edit never leaves the card unregistered, and uses `_stop_superseded_view()` (neutralizing `__cancel_callback` and `_cache_key` before `stop()`) whenever a stale view is stopped after a replacement may already be stored.
- Added `entry_display_title()` so `present_now_playing()` logs (`"Posted a new now playing card for ..."` / `"Edited now playing card for ..."`) use the configured station name when `entry.radio_station` is set instead of the stream track's raw title or URL.
- Added `INFO` logs at the start of radio card component callbacks (`np_stop`, `np_pause`, `np_resume`, `np_radio_category`, `np_radio_station`) and when `_apply_radio_title_update()` applies a title edit.
- Added real `discord.py` `ViewStore` (`store_view` / `dispatch_view`) regression tests covering initial dispatch, post-title-refresh dispatch, post-retune/pause/resume/category-select dispatch, stopped-view non-dispatch, and station-name card/log display.

## v2.9.9 — 2026-11-30

### New stuff

- Unjammed the `/radio` station switcher—picking a new station from the card no longer stalls with "PooperScooper did not respond in time" because the song-title updater was hogging the door.

### Background

- Fixed the 2.9.8 station-dropdown timeout in `NowPlayingView.station_select` and `Music._retune_radio` (`cogs/music.py`): `station_select` did not acknowledge the component interaction and `_retune_radio` waited on `session.mode_lock` before calling `interaction.response.defer()`, blowing Discord's 3-second interaction ack window whenever `mode_lock` was busy. Both `station_select` (right after `_guard` and station lookup) and `_retune_radio` (before touching `mode_lock`) now defer immediately, and `mode_lock` is no longer held across Discord HTTP calls (`_send_ephemeral`, `invalidate_current_np`, `refresh_music_presence`).
- Refactored `Music._apply_radio_title_update()` to take only short snapshot and commit `mode_lock` sections around `message.edit()`, never holding `mode_lock` across network I/O or Discord edits, and to stop/discard stale views if a retune, stop, pause, or category change wins while an edit is in flight.
- Title-only card edits no longer pass `attachments=self.disc_files(...)`, avoiding unnecessary spinning-disc GIF re-uploads on every song change while preserving the existing attachment.
- Tightened end-to-end total timeouts in `cogs/utils/radio_metadata.py` (`asyncio.timeout` across SomaFM, Radio Paradise, and ICY `readexactly` reads, plus total-deadline and cancellation checks in `_fetch_icy_title_raw_socket`), added per-guild single-in-flight fetch serialization, and promoted unexpected updater errors to `warning`/`exception` logs.
- Added offline regression tests covering immediate interaction ack under lock/edit contention, non-blocking title edits and retune races, attachment-free title edits, strict non-blocking metadata timeouts, and single in-flight fetch behavior.

## v2.9.8 — 2026-11-30

### New stuff

- `/radio` tuning static actually plays now—complete with mechanical dial clicks—instead of politely searching YouTube Music for a Windows file path and pretending nothing happened.
- The live radio card now shows what's currently spinning (`Artist – Title`) whenever the station tells us, refreshing in place every 30 seconds so you don't have to Shazam your own bot.

### Background

- Fixed the 2.9.7 static-clip bug in `Music._resolve_tuning_track()` (`cogs/music.py`): routing a local Windows file path through `_search()` omitted `source=`, so Wavelink 3.5.2 defaulted to `TrackSource.YouTubeMusic` and sent `ytmsearch:<path>` to Lavalink. `_resolve_tuning_track()` now calls `wavelink.Playable.search(str(path), source=None)` so the bare path hits Lavalink's `local` source with no search prefix, while default `/play` search behavior stays unchanged.
- Added `RADIO_TUNING_TIMEOUT_SECONDS = 4.0` and `Music._wait_radio_tuning()` so the full ~2s tuning clip (`assets/sounds/radio_tuning.mp3`, 2.04s with mechanical start/end dial clicks) finishes on track-end before starting the already-resolved station, with a 4-second safety timeout if Lavalink never emits track-end—still respecting pause/resume, `mode_lock`, `mode_generation`, and stop/retune cancellation without triggering stream-disconnect retries.
- Added `cogs/utils/radio_metadata.py` and a per-guild 30-second title updater (`Music._start_radio_title_updater` / `_run_radio_title_updater` / `_apply_radio_title_update`) that polls SomaFM's public songs JSON API (`somafm.com/songs/<channel>.json`), Radio Paradise's now-playing API (`api.radioparadise.com/api/now_playing?chan=0`, with ICY fallback), and Icecast/Shoutcast ICY `StreamTitle` blocks (skipping empty first blocks and junk asset IDs, with off-thread fallback for raw Shoutcast v1).
- YouTube stations omit the live song line without making network requests; unchanged titles skip card edits, failures fail silently and omit the line, edits preserve pause state and `browse_category` under `mode_lock`/`mode_generation`, and the per-guild updater task cancels cleanly on stop, retune, disconnect, node loss, and cog unload.

## v2.9.7 — 2026-11-30

### New stuff

- `/radio` and the card's station switcher now open with a quick burst of radio-tuning static before the stream kicks in—because channel-surfing isn't real without the dial crackle.

### Background

- Added `RADIO_TUNING_SOUND_REL_PATH` (`assets/sounds/radio_tuning.mp3`) and `Music._resolve_tuning_track()` in `cogs/music.py` to load the local static clip via Lavalink's `local` source (`Playable.search` on the resolved absolute path).
- Enabled `lavalink.server.sources.local: true` in `lavalink/application.yml.template` (and verified it in `tests/test_lavalink_template.py`).
- Updated `Music._start_radio`, `Music._retune_radio`, `Music._run_radio`, and `RadioState` (`in_tuning`, `pending_station_track`, `_play_radio_with_tuning`) so the static clip plays first while the now-playing card and voice status display only the target station, and the clip's track-end transitions straight to the already-resolved station stream without triggering stream-disconnect retries.
- Falls back directly to playing the station if the static clip fails to load or play, and respects `mode_lock`, `mode_generation`, pause/resume, and stop/retune cancellation during the clip.

## v2.9.6 — 2026-11-30

### New stuff

- `/radio` now shows `category` first, so you can pick a genre before scrolling stations—or just hit enter on a category to jump straight into its first station.
- Running `/radio` with neither option gives a polite nudge instead of joining voice empty-handed.
- The new option order on `/radio` shows up in Discord once Nick runs `!sync_commands`.

### Background

- `Music.radio` makes both `category` and `station` optional and declares `category` before `station` in the signature, `@app_commands.describe`, and `@app_commands.choices`, so Discord renders `category` first instead of hoisting a required `station` option ahead of it.
- Passing `station` plays that station (ignoring `category` for playback, while `radio_autocomplete` still filters by `interaction.namespace.category`); passing only `category` starts that category's first configured station; passing neither replies ephemerally before deferring or joining voice, and invalid/empty categories error without connecting.

## v2.9.5 — 2026-11-30

### New stuff

- The live radio card now has a category picker and a "📻 Tune to another station…" dropdown right under the buttons, so you can channel-surf without typing `/radio` again.
- Picking a category only swaps the station list—the current stream keeps rolling until you actually pick a new station, which tunes in place without leaving the voice channel.
- Same rules as Stop: you have to be in the voice channel (or hold the DJ role) to flip the dial.

### Background

- `NowPlayingView` adds two `discord.ui.Select` rows (`np_radio_category` and `np_radio_station`, capped at 25 options) on interactive radio cards only, preserving `browse_category` across pause/resume refreshes, handling uncategorized stations without inventing a category, and removing both selects on ended or timed-out cards (queue/track cards are unchanged).
- Station retunes run through `Music._retune_radio` under the per-guild `mode_lock` and `mode_generation`, resolving the new stream before committing, bumping `mode_generation` on switch, reusing the existing card with `"Tuned by **Name**"`, and leaving the current station playing with an ephemeral notice if the new stream fails to load.

## v2.9.4 — 2026-11-30

### New stuff

- `/radio` just grew from a five-station holiday pop-up into a 37-station dial—32 new streams spanning hip hop, metal, pop, electronic, lo-fi, and YouTube live mixes.
- `/radio` now has an optional `category` picker (`Hip Hop & R&B`, `Pop & Top 40`, `Rock & Metal`, `Electronic & Dance`, `Chill & Lo-fi`, `Eclectic`) so you can narrow the dial before picking your station instead of scrolling blind.
- Typing `lofi` now actually finds `1.FM lo-fi` instead of acting like hyphens are an unbreakable forcefield.
- The new `category` option on `/radio` shows up in Discord once Nick runs `!sync_commands`. Until then, `/radio` still works with the full station list.

### Background

- `ServerConfig.music_radio_stations` now reads each station's optional `category` (missing or invalid values become `None`), and `DEFAULT_RADIO_STATIONS` carries matching categories for the built-in five.
- `radio_autocomplete` reads `interaction.namespace.category` when present to filter choices to that category, or searches all stations (including uncategorized ones) capped at 25 when omitted.
- Station matching in both `radio_station_choices` and `find_radio_station` now normalizes case, spaces, hyphens, and punctuation while keeping exact name/key matches first.

## v2.9.3 — 2026-11-30

### New stuff

- If Lavalink hiccups or restarts, the music now picks itself back up instead of standing in the corner in silence.
- A broken song on Repeat or Loop no longer gets retried forever like a jukebox with a grudge. Three strikes and it's out.
- Mashing `/play`, `/radio`, and `!stop` at the same time no longer makes the bot play two things at once. One DJ at a time.
- Pausing a song no longer makes the bot think it got stuck and skip it. Take your snack break.
- A skip or a stuck track now moves the queue forward exactly once, so the next song in line doesn't get skipped too.
- SomaFM stations shrug off flaky connections without spitting garbage into your ears.

### Background

- Lavalink node drops are tracked per server. A quick reconnect re-attaches to whatever was still playing; a full Lavalink restart rejoins voice and resumes the queue or station.
- Repeat and Loop failures are counted per track with a short backoff. A track that fails three times in a row is dropped or Repeat is turned off, and an all-failing loop ends instead of spinning.
- Radio and queue switches take a per-server lock and re-check after every slow step. The idle leave only stops the station it started with, and a cancelled `/play` or `/radio` says so instead of hanging on "thinking".
- Paused time no longer counts toward a track's timeout, and each started track can advance the queue only once.
- Cog unload now retires now-playing cards, leaves voice, closes the Lavalink connection, and only then stops Lavalink.
- The Lavalink manager's blocking checks moved off the bot's event loop with timeouts, and `!status` / `!lavalink status` ask Lavalink fresh each time.
- The SomaFM relay never writes an error page into a stream that already started, handles more upstream errors, uses timeouts, and closes its connections on shutdown.

## v2.9.2 — 2026-11-30

### New stuff

- `/play` suggestions now read "Artist – Song Title", so you can finally tell the original from the 4 a.m. nightcore remix before you commit to it.
- `/radio` is now just `/radio`. Pick a station and it starts. No more `/radio start`, because the command already knew what you wanted.
- 📻 **Retired:** `/radio start` and `/radio stop` are gone. To turn the radio off, use `!stop` or smash the Stop button on the now-playing card.
- Starting a station drops a now-playing card with a Stop button right in chat, so the off switch is always one click away.
- The new `/radio` shows up once Nick runs `!sync_commands`. Until then, Discord may still show the old subcommands.

### Background

- Suggestions use the Lavalink track's author and title. A YouTube " - Topic" channel suffix is trimmed, the artist is not repeated when the title already starts with it, the track length is added only when it fits, and labels are cut to Discord's 100-character limit. The five suggestions, 400 ms debounce, and cached picks are unchanged.
- `/radio` is a single guild-only slash command with station autocomplete. The confirm prompt when a queue is playing, the two-minute empty-channel leave, and reconnect with backoff all carry over from 2.9.0.
- `!stop` now works for radio even when the voice client reference is missing, and stopping radio also stops the Lavalink player before leaving voice. The separate "Radio started" embed only appears if the now-playing card could not be posted.

## v2.9.1 — 2026-11-30

### New stuff

- `/lyrics` never made it on the air, so it was retired before anyone could ask a radio stream for the words to a station ID.
- SomaFM's ice servers took one look at Lavalink and hung up with a 403. Christmas Lounge, Christmas Rocks!, Groove Salad, and Drone Zone now actually start.

### Background

- `/lyrics` was built for 2.9.0 but never announced, so that release's notes no longer mention it. The command, the LavaLyrics plugin, and the lyrics tests are gone; `/play` and `/radio` stay put.
- SomaFM returns 403 to Lavalink 4.2.2's default HTTP User-Agent, official playlist URLs still point at the same ice hosts, and that Lavalink version has no user-agent setting. A localhost relay fetches the official streams with a User-Agent SomaFM will accept, then hands the audio to Lavalink.

## v2.9.0 — 2026-11-30

### New stuff

- `/play` now whispers up to five song suggestions as you type (title and length), so you can actually pick the track you meant instead of hoping the bot felt lucky.
- `/radio` is on the air for the holidays: SomaFM Christmas Lounge, Christmas Rocks!, and Lofi Girl Christmas, plus Groove Salad and Drone Zone when you want the vibe without the tinsel. It plays nonstop, reconnects if the stream drops, and politely leaves after two quiet minutes.
- These new slash commands appear in Discord once Nick runs `!sync_commands`. Until then, the old `!play` still works like it always has.

### Background

- `/play` sits beside `!play` and uses the same Spotify-then-YouTube search. Picking a suggestion queues that exact cached track; a pasted link or typed title still behaves like `!play`.
- `/radio` shares the one voice connection with `!play` and `/play`. If one is already going, the bot asks with a Yes/Cancel prompt before switching.
- Radio uses a two-minute empty-channel timeout so the existing immediate-alone disconnect for queued music does not kill a station in under 30 seconds.

## v2.8.19 — 2026-11-30

### New stuff

- The weekly Sunday card kicked least-used emojis, quiet channels, dead channels, and least-used commands off the guest list. One week is a short time to crown a loser.
- Most used emojis and Top bot commands now share a two-column spread, so the hits finally have room to breathe.
- The all-time card still keeps those least-used lists, because forever is long enough for "rarely used" to mean something.

### Background

- Weekly canvas is now 1440x2108 because the bottom row (and its gutter) is gone; all-time stays 1440x2456.
- The weekly mid row is now two equal columns: Most used emojis | Top bot commands.
- This is a weekly-only branch in the shared Design A renderer; the all-time layout is unchanged.

## v2.8.18 — 2026-11-29

### New stuff

- The Sunday stats card finally calls that emoji list what it is: Most used emojis, not the slightly ominous "top reactions + messages."
- Top commands is now Top bot commands, so it's clear these are the bot's greatest hits, not yours.
- Image generation slid to the left of Model mix, giving the pictures first billing before the donut chart.

### Background

- Weekly and all-time cards still share one layout, so the new titles and the panel swap show up on both.
- Image generation kept its wider column and Model mix kept the slightly narrower donut column; Voice stays on the right.

## v2.8.17 — 2026-11-28

### New stuff

- Most active now counts reacts too: every emoji you've ever slapped on a message since the dawn of the server finally gets credited.
- All-time Most active is now a true messages-plus-reacts leaderboard, so react goblins get their flowers.
- The weekly Most active board now covers the whole week (from Monday), not just since the bot's last nap.

### Background

- New tables `member_reaction_credit`, `member_reaction_done`, `member_reaction_meta`, and `member_weekly_fill` keep history backfills and live tracking from double-counting the same react. They hold user id, message id, and emoji only, with no message text, and never appear in card payloads or weekly snapshots.
- New `scripts/backfill_member_reactions.py`: REST-only, rate-limited, resumable, skips bot reactors. Both it and `backfill_member_messages.py` gained a `--weekly-fill` mode for the current week's pre-live gap.
- Live reacts on messages from before tracking began are credited once per user, emoji, and reaction type for the all-time count. Weekly still counts every add.
- `!statswipe` also deletes a member's reaction credits.

## v2.8.16 — 2026-11-28

### New stuff

- The weekly Sunday card now sports a 12-week trend graph (messages, reactions, and active members), matching the all-time card's look so you can spot the hype waves at a glance.
- The all-time card now matches the weekly layout too: the same five KPI tiles (messages, reactions, unique members all-time, voice minutes, and image gens), model mix, image-gen panel, and a voice breakdown with channels and hourly bars (voice tracking since Nov 19).
- The Most active leaderboard tidied up its act: the per-member breakdown hides a count while it's still zero, so no more staring at "0 reacts" until reactions actually start rolling in.

### Background

- Weekly and all-time cards now share a single layout so they stay in sync; dead channels remain weekly-only, and the all-time bottom row is balanced without it.
- All-time KPI captions use "since" or "tracking since" instead of week-over-week deltas, the all-time Active members tile counts unique members with any stored activity rather than summing weekly actives, and commands moved out of the all-time KPI row into the Top commands panel total.
- All-time image generation displays runs, average time, model mix, and resolution/steps only; success rate and kept/regen/edit outcomes remain weekly-only because they are not meaningful all-time. Resolution, steps, timing, and voice minutes are tracked since Nov 19, 2026, while image-gen model totals go back further.
- The Most active subtitle omits a zero messages or reactions count.

## v2.8.15 — 2026-11-28

### New stuff

- The Sunday stats card now sports two new leaderboards on both the weekly and all-time views: Most active (messages + reactions) and Most time in voice, so everyone can see who actually lives here.
- Leaderboard entries show your server nickname and server-specific avatar, with zero pings to ruin your Sunday.
- Admin stats now track per-member messages, reactions given, and voice time to feed those rankings—all-time message counts are already backfilled from day one, while reactions and voice start ticking from this deploy.

### Background

- Per-member stats store counts only, never message text, and messages have a 30-second per-member cooldown so rapid-fire spam can't pad the board.
- A standalone REST-only history script backfills all-time per-member message counts (resumable with its own checkpoints and the same per-channel cooldown).
- Added an owner-only `!statswipe <user>` prefix command to wipe one member's stored activity counts (no new slash commands, no tree sync needed).
- The stats card is taller to fit the new section, and its footer now reads: "Counts only. Message text and prompts are not stored."
- Member names and avatars are fetched on the fly only when drawing a card and never persisted; closed-week snapshots still contain no user IDs.

## v2.8.14 — 2026-11-28

### New stuff

- The Sunday stats card's top emoji list now gives credit where it's due: custom emojis typed in messages count alongside reactions, not just reaction clicks. (Least-used already worked this way.)

### Background

- Top rankings now sum reaction counts and typed message-emoji uses, matching how least-used rankings already worked.
- Section labels now read reactions + messages, while the card's overall reaction totals stay reaction-events only.

## v2.8.13 — 2026-11-27

### New stuff

- Admin weekly stats now track custom server emojis used in messages, not just as reactions, so the least-used and unused emoji list is accurate.
- A one-time history scan fills in message-emoji use from the start of the server; live tracking continues from this deploy.

### Background

- Message-emoji counts are stored separately from reaction counts; least-used rankings sum both.
- The history backfill is a standalone REST script with its own checkpoints and does not rewrite reaction totals.
- Mentions inside code blocks are skipped, and message edits and deletes are ignored (matching reaction removals).

## v2.8.12 — 2026-11-27

### New stuff

- Two Turkey Hunt Golden Hours today (3:00–4:00 PM PT and 7:00–8:00 PM PT): each hour announces once in `#general` and drops 5 forced Golden turkeys (✨, 100 points) with a 5-minute lifetime. Normal Black Friday drops that would collide are deferred cleanly around those hours, still before the daily cutoff.

## v2.8.11 — 2026-11-26

### New stuff

- `!status` and `!status admin` stay "All systems operational" when Palworld is just offline/idle. The Palworld offline indicator uses a neutral white dot instead of red.

## v2.8.10 — 2026-11-26

### New stuff

- Turkey hunt daily recaps stay under Discord's 2,000-character limit, with a short note if some catches are omitted, and a bad request no longer kicks off a retry loop.
- Image generation recovers from unknown models, empty outputs, and worker hiccups instead of stalling.
- Music reconnects more cleanly, and the local Lavalink port check no longer mistakes `:23330` for `:2333`.
- Birthday announcements keep going if one send fails, and the day's state still gets saved.
- Bingo card generation no longer blocks the bot, and two cards at once won't smash into each other.

### Background

- Palworld RCON I/O runs off the event loop with a timeout, plus proper packet framing and two-packet auth.
- Weekly stats roll back a failed `COMMIT`, wrap the flush loop, and use SQLite WAL.
- Birthday and gametime writes use snapshots/deepcopies; the birthday hourly loop is cancelled on unload; Feb 29 leap-year validation and guild-only/DM guards are fixed; gametime global reset is owner-only.
- Candy hunt no longer auto-syncs the guild command tree on load.
- `/grok` error text redacts webhook URL host and path; `json_store` expires stale locks after 30s and lock waits stay off the event loop so a timeout cannot wipe weekly usage.
- Turkey hunt persists pending deletes and cleanup across ticks, and final avatar revert only runs after the hunt is actually over.
- Admin access checks use role IDs only.

## v2.8.9 — 2026-11-26

### New stuff

- Black Friday turkey hunt is a 50-drop stampede: randomized times, all inside 5:00 AM–10:00 PM PT, 15 minutes to grab one, and a guaranteed Golden on the last slot.
- Black Friday odds are their own table: Regular 50%, Plump 22%, Doorbuster 15%, Golden 13%. Every other day keeps Regular 75% / Plump 20% / Golden 5%.
- New mid-tier turkey: Doorbuster (🏷️, 60 points). The Monday winner wrap-up counts them when any were caught.
- `splice_day_schedule` can replace one day's pending slots without touching the rest of the hunt book.

### Background

- Rarity is rolled with `items_for_day` at post time, so tonight's remaining Thanksgiving drops stay on the original three-tier table. The live Nov 27 schedule is spliced at deploy; other days, scores, and catches are left alone.


## v2.8.8 — 2026-11-26

### New stuff

- `!status` is now a public health card: a short banner, grouped fields, and none of the bot's local paths, PIDs, source info, or host:port.
- `!status admin` is a new diagnostics view for the bot owner, Discord administrators, or the MTS `illuminaughty` role.
- `!about` is back.
- `!statscard` is still owner-only, and the command description now says so.

### Background

- Public `!status` no longer mixes machine diagnostics into the public page. Local ComfyUI and Lavalink details live under `!status admin` only.


## v2.8.7 — 2026-11-25

### New stuff

- 🔔 PooperScooper updates now come with a Notify me button that gives you the Pooperscooper Updates role

### Background

- Owner-only `!announce`, `!announce preview`, and `!announce_setup`.


## v2.8.6 — 2026-11-25

### New stuff

- `/remind` is gone (Discord has built-in reminders now). `/grok` can still set reminders.
- `/stats optout` and `/stats optin` are removed.

### Background

- Opt-out storage is removed. The reminder engine is kept for `/grok`.

## v2.8.5 — 2026-11-23

### New stuff

- Top commands now include every bot's slash command, with the other bot's name (`/play · MatchBox`). PooperScooper's own commands stay unlabeled.
- Least-used commands are still this bot only.
- Prefix and slash commands stay on separate rows on the stats cards.
- ComfyUI source, root, PID, and startup error are owner-only lines on !status. `/imagegen status` is no longer a slash command.
- `/halloweenify` stays config-gated. Invoking the leftover command off-season replies that it is unavailable.

### Background

- Other bots' prefix commands are not tracked.
- History backfill tags each slash use with the application id and bot name. `--retag-bots` can retag a database copy and refuses the live database.
- !reload_music is owner-only.
- Removed !join, !count, !stats, !about, !uptime, !played, and !save. Dropping a slash command on Discord happens when Nick runs !sync_commands.

## v2.8.4 — 2026-11-23

### New stuff

- Older image gens now show the model they were made with.
- The all-time image-gen panel tracks since May 2025.
- The all-time image-gen panel lists how many gens used each model.
- !play and /play, and other prefix and slash twins, are one combined row.
- Weekly busiest hours only show this week's hours.
- Least-used commands only list commands the bot currently has loaded.
- The weekly stats card now posts in #illuminaughty.

### Background

- Caption model labels from the older hyphen form are counted. Preview text alone is not.
- The image-gen date comes from the earliest recorded image gen. Voice still uses the live-tracking date.
- Prefix and slash counts for the same command are summed on the weekly and all-time lists.

## v2.8.3 — 2026-11-23

### New stuff

- After Sunday's post, !statscard and previews show the week that just closed instead of an empty new-week stub under the old title.
- The weekly model mix no longer borrows all-time numbers. A week with no image gens says n/a.
- Weekly top commands only lists commands that were actually used that week.
- Owner-only admin commands stay off the command lists.
- All-time and weekly snapshots can include historical #image-diffusion gens and historical MTS slash commands.

### Background

- The close saves the full closed-week card, and a rebuild script can refill the Nov 16 week.
- Owner-only names come from a prefix-versus-slash filter.
- History backfill scripts are idempotent, REST-only, and MTS only.

## v2.8.2 — 2026-11-22

### New stuff

- Inbox and Party Prompt image jobs now count on the stats cards like /imagegen.
- All-time quiet channels show real names and only rooms that have had messages.
- Least-used commands now shows the bottom of the real command list, including unused commands.
- All-time history will go back to the start of the MTS server (January 2022).

### Background

- Image stats hook runs on the background generation path using the job guild id.
- Idempotent closed-week imagegen correction helper.
- Command split is top 5 and least-used 5.
- Card name lookup covers all-time channel lists.

## v2.8.1 — 2026-11-21

### New stuff

- Sunday's stats post is now two cards, This Week and All Time, so week numbers and history are not mixed in one table. The week card has vs-last-week changes; all-time is since May 18.
- Custom emojis on the cards now show the real image plus the name.
- All-time history goes back about six months. Image gen and voice say when tracking started, instead of looking like a long stretch of zeros.
- Command rankings only count real bot commands (no glued leftovers like !playhttps://...).

### Background

- Offline REST backfill script (checkpoints, no double-counting, does not take the live bot down)
- On-disk emoji image cache
- Command registry filter and a one-time cleanup of junk prefix-command rows
- Tests updated for the two cards, backfill, emoji cache, and command filter

## v2.8.0 — 2026-11-18

### New stuff

- A weekly stats card posts every Sunday at 9 PM PT. It will move to #illuminaughty later.
- The card is a dashboard of busiest and quietest channels, dead channels, top reactions, least-used custom emojis, commands, image generation, active members versus last week, busiest hours in PT, and voice.
- `/stats optout` stops counting you as an active member in this server. `/stats optin` turns that back on.

### Background

- New weekly stats cog stores only aggregate counts in SQLite, plus this week's active-member list (cleared weekly) and the opt-out list. No message text, prompts, or per-person totals.
- Owner command `!statscard` posts the current card without closing the week.

## v2.7.3 — 2026-11-16

### Background

- Image buttons no longer error when a deleted message's timer runs out, or when a click arrives after the interaction expired.

## v2.7.2 — 2026-11-15

### New stuff

- Inbox / Party Prompt image jobs can now post in the MTS image channel, in the same style as /imagegen, credited to MTS Party Prompts. Mentions stay off.

### Background

- Removed the hard block on the production MTS image channel. Jobs still post only to the configured channel, and a job that names a different channel is refused.

## v2.7.1 — 2026-11-15

### New stuff

- Inbox generate jobs now post with the same caption, prompt details, and buttons as /imagegen generate, attributed to MTS Party Prompts.

## v2.7.0 — 2026-11-15

### New stuff

- The bot can pick up image jobs dropped in an inbox folder and post them to a configured channel. This stays off unless `mts_image_jobs.enabled` is turned on. The default channel is the support test channel, not MTS #image-diffusion.

## v2.6.1 — 2026-11-15

### New stuff

- Image edits with huge photos no longer time out

## v2.6.0 — 2026-11-14

### New stuff

- new image models Qwen-Image 2.1, FLUX 3 Klein (realism), LUSTIFY (realism, NSFW)
- /imagegen models tagged [Anime][NSFW]/[Realism][SFW]
- upgraded One Obsession Anima v5, One Obsession Illustrious v24, better Identity Edit
- image queue now 30 (was 5)
- removed Z-Image Turbo (defaults move to WAI Illustrious)
- new /grok and /remind
- Malfoyd 5 shared daily rerolls and attachment fallback for broken previews
- playlists keep playing when a song errors
- hidden easter eggs
- Thanksgiving turkey hunt engine (coming soon, off by default)

### Background

- ComfyUI engine upgrade to 0.45.3
- music/Lavalink reliability
- voice status
- Shepherd's Farm server config
