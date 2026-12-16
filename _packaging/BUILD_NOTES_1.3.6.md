# Novel Polisher 1.3.6 build notes (not released)

Status: source changes only, in the box copy /workspace/np136 and synced to E:\projects\novel polisher-dev on 2026-12-16 (Europe/Oslo).
No commit, no push, no tag, no release. The user's install (E:\projects\novel polisher) and her mum's PC/data are untouched.
Publishing waits for the user's "build".

## Problem
On mum's PC, the Listen tab said "woman" as "wo man", "her" as "har", "life" as "lifa", "house" as "housa" (book: Rebirth Space Pretty Girl).

## Root cause
1. The auto-glossary (polisher.merge_glossary) accepted anything the model listed as a character. Mum's glossary had 1,466 auto
   characters, including "Woman A", "Her Majesty", "Eternal Life", "The Old Man", "Guest B".
2. listen.auto_names split every glossary name into words, and listen.respell turned every word that can be read as pinyin
   syllables into a Chinese respelling ("Her" = he+r -> "Har", "Woman" = wo+man -> "Waw-mahn", "Life" = li+fe -> "Lee-fuh",
   "House" = hou+se -> "Hoh-suh"). Only a small hand list (_ENGLISH) stopped this.
3. listen.apply_pron applied these respellings book-wide, case-insensitively, so every ordinary "her", "woman", "life", "house" changed.

## Changes
- wordcheck.py (new): PINYIN syllables, COMMON_EN (18,478 common English words, from wordfreq zipf >= 3.3, minus pinyin syllables and
  rare first names; embedded zlib+base64 because PyInstaller only bundles templates as data), TITLE_WORDS, WordStats (counts lowercase /
  mid-sentence capitalized / sentence-start occurrences in a text), is_ordinary_word(word, stats).
  Rule: the book's own text decides. A word written in lowercase in the book is English (pinyin-shaped words need at least 3 lowercase uses
  and 3x more lowercase than mid-sentence capitalized, so surnames like Song/Long survive a few "song"/"long"). Without text evidence:
  the COMMON_EN list.
- listen.py: _ENGLISH removed. respell(word, stats) skips ordinary words. auto_names builds WordStats over up to 400 evenly spread polished
  chapters (or original chapters if none polished) and caches per book (key: glossary.json mtime, polished count // 25, chapter count).
  New helpers book_word_stats, _auto_key, _sample_nums. apply_pron: automatic respellings only match a word that starts with a capital
  letter (scoped (?-i:X) in the same single-pass regex); saved/typed pronunciation rows still match any case and still win.
- polisher.py: auto_name_problem(name, stats) rejects labels (role + single capital letter or number), names starting with "The", and names
  made only of TITLE_WORDS / ordinary words. merge_glossary(gl, found, chapter_num, text=None) uses it for NEW automatic characters only
  (existing and user entries untouched), logs rejections; _polish_chapter passes the chapter source text.
  ollama_chat gained think= and model=; new ollama_show and thinking_mode ("high" for gpt-oss, True for models whose /api/show
  capabilities include "thinking", None otherwise). BUSY_CHECKS lets start_job refuse while a glossary review runs.
- glossary_review.py (new): Review glossary background job. One Ollama call per automatic character (name, gender, pronouns, notes, target,
  first_ch, seen, gender_changes + ~900-char excerpt around the name in its first chapter, original text first then polished). JSON answer
  keep / rename / remove / fix_gender + reason. State in projects/<slug>/glossary_review.json, saved every 5 entries and on stop/error;
  resume skips entries already reviewed unless their name/gender/pronouns/notes changed. Stops after 3 failures in a row (Ollama down).
  Refuses to start while a polish job runs. apply(): backup to projects/<slug>/glossary_backups/glossary-YYYYmmdd-HHMMSS.json, then remove /
  rename (merge into an existing entry with that name) / fix gender; changed entries become the user's (auto False).
- app.py: routes GET /api/projects/<slug>/glossary/review, POST .../review/start {model}, .../stop, .../reset, .../apply {keys},
  GET /api/glossary_review/model_info?model=.
- templates/index.html: "Review glossary with a model" card on the Glossary page (model dropdown defaulting to the project model, thinking
  hint incl. "Mistral Small cannot think", Start/Resume, Stop, Start over, progress + ETA, suggestions table with tick boxes, Tick all /
  Untick all, Apply ticked). Separate <script id="gr-script">; nothing matches the plain-variant strip patterns.
- prompts.json: new "glossary_review" section (_about, system, user); same defaults in glossary_review.REVIEW_DEFAULTS. The updater merges
  new keys into existing prompts.json.
- VERSION 1.3.6; version.json version/tag/notes 1.3.6. The "exe" block still holds the 1.3.5 sizes/SHA-256 and must be refreshed at build
  time (as for earlier releases).
- _packaging/build_exe.ps1 (legacy portable build): also copies wordcheck.py, glossary_review.py, desktop_entry.py.

## Checks done (no behaviour tests)
- py_compile of app.py, polisher.py, listen.py, wordcheck.py, glossary_review.py; node --check on the three index.html script blocks;
  Flask app imports, the 6 new routes are registered, GET / renders.
- Pure functions on mum's glossary + polished ch1-20 text (box copy, not her PC):
  - no longer respelled: Her, Life, House, Woman, Water, Tiger, Teacher, Mama, Queen, Ama, Yuri, Manager, Duke, Ale (14 of 720).
  - still respelled: Li, Chen, Wei, Song, Murong, Lingran, Gao, Zhuang, Tian ...
  - newly respelled (were in _ENGLISH, now decided by the text, and only when capitalized): Sun, Mo, Yang, Da, Ma, Ding, Pan, Wan, Fan, Tang, Ping, Bo.
  - "Song said a song. Her house was there; her life. A woman came." -> 1.3.5: "Soong said a Soong. Har Hoh-suh was there; Har Lee-fuh. A Waw-mahn came."
    1.3.6: "Soong said a song. Her house was there; her life. A woman came."
  - merge filter on mum's 1,466 auto characters: 129 rejected without text (102 only titles/ordinary words, 21 labels, 6 start with "The");
    141 with ch1-20 text as evidence. Kept: Mrs. Gao, Uncle Zhuang, Sister-in-law Tian, Lin Lingran, Brother Li.

## Release steps (when she says "build")
Commit, run _packaging/build_release_exes.ps1, fill version.json "exe" sizes/SHA-256, push, tag v1.3.6, publish the release.
Mum's PC: the updater brings the fix; her existing glossary still has the old bad entries (only new ones are filtered) - the Listen fix works
anyway, and Review glossary can clean them up.
