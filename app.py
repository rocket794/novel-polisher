"""app.py - Novel Polisher: standalone Flask UI on 127.0.0.1:5050 (env POLISHER_PORT)."""
import os
import re
import threading
import time
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_from_directory

import polisher as P
import glossary_review as GR
import update_check as UC
import lan_logs as LAN
import listen
import audiobook as AB
import player

app = Flask(__name__, template_folder=str(P.APP_DIR / "templates"))
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
app.config["JSON_AS_ASCII"] = False
try:
    app.json.ensure_ascii = False
except Exception:
    pass

listen.register(app)  # Listen tab (text-to-speech)
player.register(app)  # 1.4.0: audiobook player (/player, Listen on phone)


def err(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


def _proj_or_404(slug):
    try:
        proj = P.load_project(slug)
    except ValueError:
        abort(404)
    if not proj:
        abort(404)
    return proj


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/models")
def api_models():
    url = request.args.get("url") or ""
    slug = request.args.get("slug") or ""
    if not url and slug:
        try:
            url = str(((P.load_project(slug) or {}).get("settings") or {}).get("ollama_url") or "").strip()
        except ValueError:
            url = ""
    url = url or P.default_settings().get("ollama_url", "http://127.0.0.1:11434")
    try:
        return jsonify({"ok": True, "models": P.ollama_models(url)})
    except Exception as e:
        return jsonify({"ok": False, "models": [], "error": "Ollama not reachable at %s: %s" % (url, e)})


@app.get("/api/presets")
def api_presets():
    pr = P.load_prompts()
    return jsonify({"modes": {k: v.get("label", k) for k, v in pr.get("modes", {}).items()},
                    "name_styles": {k: v.get("label", k) for k, v in pr.get("name_styles", {}).items()},
                    "defaults": P.default_settings()})


@app.get("/api/projects")
def api_projects():
    return jsonify({"projects": P.list_projects(), "job": P.job_status()})


def _create(path, name):
    try:
        slug = P.create_project(path, name)
    except Exception as e:
        return err("could not read this EPUB: %s" % e)
    return jsonify({"ok": True, "slug": slug})


@app.post("/api/projects/upload")
def api_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return err("no file uploaded")
    name = os.path.basename(f.filename)
    if not name.lower().endswith(".epub"):
        return err("please upload an .epub file")
    P.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.\- ]+", "_", name)
    dst = P.UPLOADS_DIR / ("%s_%s" % (time.strftime("%Y%m%d-%H%M%S"), safe))
    f.save(str(dst))
    return _create(dst, name)


@app.post("/api/projects/load_path")
def api_load_path():
    data = request.get_json(silent=True) or {}
    p = (data.get("path") or "").strip().strip('"')
    if not p:
        return err("give the full path of an .epub file")
    path = Path(p)
    if not path.is_file() or path.suffix.lower() != ".epub":
        return err("not an .epub file: %s" % p)
    return _create(path, path.name)


@app.delete("/api/projects/<slug>")
def api_delete(slug):
    _proj_or_404(slug)
    try:
        P.delete_project(slug)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True})


@app.get("/api/projects/<slug>")
def api_project(slug):
    proj = _proj_or_404(slug)
    gl = P.load_glossary(slug)
    chs = proj.get("chapters", [])
    counts = {s: sum(1 for c in chs if c.get("status") == s) for s in ("pending", "done", "error", "working")}
    return jsonify({"slug": slug, "title": proj.get("title"), "author": proj.get("author"), "language": proj.get("language"),
                    "source_file": proj.get("source_file"), "settings": proj.get("settings", {}),
                    "synopsis": proj.get("synopsis", ""), "synopsis_polished": proj.get("synopsis_polished", ""),
                    "chapters": chs, "counts": counts, "job": P.job_status(slug),
                    "glossary_counts": {"characters": len(gl["characters"]), "terms": len(gl["terms"])},
                    "scan": P.scan_status(slug),
                    "quality_check": P.quality_check_status(slug),
                    "regen_titles": P.regen_titles_status(slug),
                    "one_click_fix": P.one_click_fix_status(slug),
                    "exports": P.list_exports(slug)})


@app.post("/api/projects/<slug>/settings")
def api_settings(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "settings": P.update_settings(slug, request.get_json(silent=True) or {})})


@app.get("/api/projects/<slug>/scan")
def api_scan_status(slug):
    _proj_or_404(slug)
    return jsonify(P.scan_status(slug))


@app.post("/api/projects/<slug>/scan")
def api_scan_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    try:
        st = P.start_scan(slug)
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "scan": st})


@app.post("/api/projects/<slug>/scan/stop")
def api_scan_stop(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "scan": P.stop_scan()})


@app.get("/api/projects/<slug>/quality-check")
def api_qc_status(slug):
    _proj_or_404(slug)
    return jsonify(P.quality_check_status(slug))


@app.post("/api/projects/<slug>/quality-check")
def api_qc_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    try:
        st = P.start_quality_check(slug)
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "quality_check": st})


@app.post("/api/projects/<slug>/quality-check/stop")
def api_qc_stop(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "quality_check": P.stop_quality_check()})


@app.post("/api/projects/<slug>/quality-check/requeue-flagged")
def api_qc_requeue_flagged(slug):
    _proj_or_404(slug)
    try:
        res = P.requeue_flagged_chapters(slug)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "result": res})


@app.post("/api/projects/<slug>/quality-check/prepare-pass2")
def api_qc_prepare_pass2(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        res = P.prepare_pass2(slug, mode=d.get("mode") or None, input_source=d.get("input_source") or "polished")
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "result": res})


@app.get("/api/projects/<slug>/regen-titles")
def api_regen_titles_status(slug):
    _proj_or_404(slug)
    return jsonify(P.regen_titles_status(slug))


@app.post("/api/projects/<slug>/regen-titles")
def api_regen_titles_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    scope = str(d.get("scope") or "duplicates").strip().lower()
    try:
        st = P.start_regen_titles(slug, scope=scope)
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "regen_titles": st})


@app.post("/api/projects/<slug>/regen-titles/stop")
def api_regen_titles_stop(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "regen_titles": P.stop_regen_titles()})


@app.get("/api/projects/<slug>/one-click-fix")
def api_ocf_status(slug):
    _proj_or_404(slug)
    return jsonify(P.one_click_fix_status(slug))


@app.post("/api/projects/<slug>/one-click-fix")
def api_ocf_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    try:
        st = P.start_one_click_fix(slug)
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "one_click_fix": st})


@app.post("/api/projects/<slug>/one-click-fix/stop")
def api_ocf_stop(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "one_click_fix": P.stop_one_click_fix()})


@app.post("/api/projects/<slug>/start")
def api_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    try:
        job = P.start_job(slug, d.get("start_ch"), d.get("end_ch"), bool(d.get("force")))
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "job": job})


@app.post("/api/projects/<slug>/retry_failed")
def api_retry_failed(slug):
    """1.3.10: polish the failed chapters again (body: chapters = [numbers], or none = all failed)."""
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    try:
        job = P.retry_failed(slug, d.get("chapters"))
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "job": job})


@app.post("/api/projects/<slug>/stop")
def api_stop(slug):
    return jsonify({"ok": True, "job": P.stop_job()})


@app.post("/api/projects/<slug>/chapter/<int:num>/repolish")
def api_repolish(slug, num):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if d.get("settings"):
        P.update_settings(slug, d["settings"])
    try:
        job = P.start_job(slug, num, num, True)
    except (RuntimeError, ValueError) as e:
        return err(e, 409)
    return jsonify({"ok": True, "job": job})


@app.get("/api/projects/<slug>/chapter/<int:num>")
def api_chapter(slug, num):
    _proj_or_404(slug)
    try:
        return jsonify(P.chapter_view(slug, num))
    except KeyError:
        abort(404)


@app.post("/api/projects/<slug>/chapter/<int:num>")
def api_chapter_save(slug, num):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    text = d.get("polished") or ""
    if not text.strip():
        return err("the polished text is empty")
    P.save_manual_edit(slug, num, text, d.get("title"))
    return jsonify({"ok": True})


def _glossary_payload(slug):
    gl = dict(P.load_glossary(slug))
    gl["can_undo_glossary_apply"] = P.can_undo_glossary_apply(slug)
    baks = P.list_glossary_backups(slug)
    gl["has_backup"] = bool(baks)
    gl["latest_backup"] = baks[0]["name"] if baks else ""
    return gl


@app.get("/api/projects/<slug>/glossary")
def api_glossary(slug):
    _proj_or_404(slug)
    return jsonify(_glossary_payload(slug))


def _prep_glossary(slug, d):
    """The glossary the Glossary tab sent, with the program's fields (auto, seen, first_ch, aliases) taken over from the
    saved one. Call with P._LOCK held."""
    old = P.load_glossary(slug)
    oldc = {P._key(c.get("name")): c for c in old["characters"]}
    oldt = {P._key(t.get("source")): t for t in old["terms"]}
    d.setdefault("characters", [])
    d.setdefault("terms", [])
    for c in d.get("characters", []) or []:
        if not isinstance(c, dict):
            continue
        prev_name = str(c.pop("_prev_name", "") or "").strip()
        o = oldc.get(P._key(c.get("name"))) or (oldc.get(P._key(prev_name)) if prev_name else None)
        renamed = bool(prev_name and P._key(prev_name) != P._key(c.get("name")))
        if "aliases" in c:                                   # 1.4.3: aliases are edited on the Glossary tab
            c["aliases"] = P.alias_list(c.get("aliases"), c.get("name"))
        if renamed:
            # 1.5.1: auto-preserve previous name as alias so Apply Glossary to Chapters knows old -> new immediately
            base_als = list(c.get("aliases") if "aliases" in c else ((o or {}).get("aliases") or []))
            c["aliases"] = P.alias_list([prev_name] + base_als, c.get("name"))
        same = (not renamed) and o and all((o.get(k) or "") == (c.get(k) or "") for k in ("name", "gender", "pronouns", "target", "notes"))
        if same and "aliases" in c:
            same = [P._key(a) for a in P.alias_list(o.get("aliases") or [], o.get("name"))] == [P._key(a) for a in c["aliases"]]
        c["auto"] = bool(o and o.get("auto") and same)  # an edited row becomes a user entry the model never overwrites
        if not c["auto"]:
            c["edited"] = True
        elif o and o.get("edited"):
            c["edited"] = True
        if o:
            c.setdefault("seen", o.get("seen"))
            c.setdefault("first_ch", o.get("first_ch"))
            if o.get("aliases"):
                c.setdefault("aliases", o.get("aliases"))
    for t in d.get("terms", []) or []:
        if not isinstance(t, dict):
            continue
        o = oldt.get(P._key(t.get("source")))
        same = o and all((o.get(k) or "") == (t.get(k) or "") for k in ("source", "target", "notes"))
        t["auto"] = bool(o and o.get("auto") and same)
        if o:
            t.setdefault("seen", o.get("seen"))
            t.setdefault("first_ch", o.get("first_ch"))
    return d


@app.post("/api/projects/<slug>/glossary")
def api_glossary_save(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    with P._LOCK:
        gl = P.save_glossary(slug, _prep_glossary(slug, d))
    return jsonify({"ok": True, "glossary": gl})


@app.post("/api/projects/<slug>/glossary/merge")
def api_glossary_merge(slug):
    """1.4.3 "Merge into...": one character row becomes an alias of another. The rows on screen (sent as "glossary") are
    saved first, so unsaved edits are kept; glossary.json is backed up before anything changes."""
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    src, dst = str(d.get("source") or "").strip(), str(d.get("target") or "").strip()
    if not src or not dst:
        return err("choose the character to merge into", 400)
    with P._LOCK:
        if P.JOB.get("running") and P.JOB.get("slug") == slug:
            return err("a polish job is running on this book; stop it before merging", 409)
        if GR.REVIEW.get("running") and GR.REVIEW.get("slug") == slug:
            return err("the glossary review is running on this book; stop it before merging", 409)
        backup = P.backup_glossary(slug)
        gl = _prep_glossary(slug, d["glossary"]) if isinstance(d.get("glossary"), dict) else P.load_glossary(slug)
        try:
            res = P.merge_character_into(gl, src, dst)
        except ValueError as e:
            return err(e, 400)
        gl = P.save_glossary(slug, gl)
    res["backup"] = backup
    return jsonify({"ok": True, "glossary": gl, "result": res})


# ---------------------------------------------------------------- 1.4.4: Restore backup and Audit aliases
@app.get("/api/projects/<slug>/glossary/backups")
def api_glossary_backups(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "backups": P.list_glossary_backups(slug)})


@app.post("/api/projects/<slug>/glossary/restore")
def api_glossary_restore(slug):
    """Copy a backup from glossary_backups/ over glossary.json (the current one is backed up first)."""
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    if GR.REVIEW.get("running") and GR.REVIEW.get("slug") == slug:
        return err("the glossary review is running on this book; stop it before restoring a backup", 409)
    try:
        res = P.restore_glossary_backup(slug, d.get("name"))
    except ValueError as e:
        return err(e, 400)
    except RuntimeError as e:
        return err(e, 409)
    gl = res.pop("glossary", None)
    return jsonify({"ok": True, "result": res, "glossary": gl})


@app.get("/api/projects/<slug>/glossary/audit_aliases")
def api_glossary_audit_aliases(slug):
    """Aliases that look like a different person (same-sentence check and pronoun check, no model)."""
    _proj_or_404(slug)
    try:
        return jsonify(dict(GR.audit_aliases(slug), ok=True))
    except RuntimeError as e:
        return err(e, 409)


@app.post("/api/projects/<slug>/glossary/split_alias")
def api_glossary_split_alias(slug):
    """Split ticked aliases out of their character into their own rows (backup first)."""
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    items = d.get("items")
    if items is None and d.get("alias"):
        items = [{"main": d.get("main"), "alias": d.get("alias"), "gender": d.get("gender")}]
    try:
        res = GR.split_aliases(slug, items or [])
    except ValueError as e:
        return err(e, 400)
    except RuntimeError as e:
        return err(e, 409)
    gl = res.pop("glossary", None)
    return jsonify({"ok": True, "result": res, "glossary": gl})


@app.post("/api/projects/<slug>/glossary/clean")
def api_glossary_clean(slug):
    _proj_or_404(slug)
    try:
        res = P.clean_glossary(slug)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "result": res, "glossary": _glossary_payload(slug)})


@app.post("/api/projects/<slug>/glossary/restore-backup")
def api_glossary_restore_latest(slug):
    _proj_or_404(slug)
    try:
        res = P.restore_latest_glossary_backup(slug)
    except FileNotFoundError as e:
        return err(e, 404)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "result": res, "glossary": _glossary_payload(slug)})


@app.post("/api/projects/<slug>/glossary/apply-preview")
def api_glossary_apply_preview(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "preview": P.preview_glossary_apply(slug)})


@app.post("/api/projects/<slug>/glossary/apply")
def api_glossary_apply(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    rules = d.get("rules") if isinstance(d.get("rules"), list) else []
    try:
        res = P.apply_glossary_to_chapters(slug, rules)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "result": res})


@app.post("/api/projects/<slug>/glossary/apply-undo")
def api_glossary_apply_undo(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        res = P.undo_glossary_apply(slug, force_all=bool(d.get("force_all")))
    except FileNotFoundError as e:
        return err(e, 404)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "result": res})


@app.post("/api/projects/<slug>/glossary/clear")
def api_glossary_clear(slug):
    _proj_or_404(slug)
    try:
        gl = P.clear_glossary(slug)
    except RuntimeError as e:
        return err(e, 409)
    return jsonify({"ok": True, "glossary": gl})


@app.get("/api/projects/<slug>/glossary/review")
def api_review_status(slug):
    _proj_or_404(slug)
    return jsonify(dict(GR.status(slug), ok=True))


@app.post("/api/projects/<slug>/glossary/review/start")
def api_review_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        return jsonify(dict(GR.start(slug, d.get("model"), retry_skipped=bool(d.get("retry_skipped")), keys=d.get("keys")), ok=True))
    except (RuntimeError, ValueError) as e:
        return err(e, 409)


@app.post("/api/projects/<slug>/glossary/review/stop")
def api_review_stop(slug):
    _proj_or_404(slug)
    GR.stop()
    return jsonify(dict(GR.status(slug), ok=True))


@app.post("/api/projects/<slug>/glossary/review/reset")
def api_review_reset(slug):
    _proj_or_404(slug)
    try:
        return jsonify(dict(GR.reset(slug), ok=True))
    except RuntimeError as e:
        return err(e, 409)


@app.post("/api/projects/<slug>/glossary/review/apply")
def api_review_apply(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, "result": GR.apply(slug, d.get("keys") or [])})
    except (RuntimeError, ValueError) as e:
        return err(e, 409)


@app.get("/api/glossary_review/model_info")
def api_review_model_info():
    model = request.args.get("model") or ""
    url = request.args.get("url") or ""
    slug = request.args.get("slug") or ""
    if not url and slug:
        try:
            url = str(((P.load_project(slug) or {}).get("settings") or {}).get("ollama_url") or "").strip()
        except ValueError:
            url = ""
    url = url or P.default_settings().get("ollama_url", "http://127.0.0.1:11434")
    return jsonify({"ok": True, "model": model, "think": P.thinking_mode(url, model) if model else None})


@app.get("/api/projects/<slug>/glossary/review/models")
def api_review_models(slug):
    _proj_or_404(slug)
    return jsonify(dict(GR.models_status(slug), ok=True))


@app.post("/api/projects/<slug>/glossary/review/models/pull")
def api_review_pull(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, "pull": GR.pull_start(slug, d.get("model"))})
    except RuntimeError as e:
        return err(e, 409)


@app.post("/api/projects/<slug>/glossary/review/models/pull/cancel")
def api_review_pull_cancel(slug):
    _proj_or_404(slug)
    return jsonify({"ok": True, "pull": GR.pull_cancel()})


@app.post("/api/projects/<slug>/glossary/review/models/start_ollama")
def api_review_start_ollama(slug):
    _proj_or_404(slug)
    try:
        return jsonify(dict(GR.start_ollama(slug), ok=True))
    except (RuntimeError, OSError) as e:
        return err(e, 409)


@app.get("/api/update/status")
def api_update_status():
    if request.args.get("check") == "1":          # 1.4.0: page load - throttled to once per 10 minutes
        return jsonify(dict(UC.maybe_check(), ok=True))
    return jsonify(dict(UC.status(), ok=True))


@app.post("/api/update/check")
def api_update_check_now():
    P.log_event("update window: Check now")
    return jsonify(dict(UC.check(), ok=True))


@app.post("/api/update/settings")
def api_update_settings():
    d = request.get_json(silent=True) or {}
    try:
        key = UC.save_check_every(d.get("check_every"))
    except (ValueError, OSError) as e:
        return err(e, 400)
    P.log_event("update window: check interval set to %s" % key)
    return jsonify(dict(UC.status(), ok=True))


@app.post("/api/update/install")
def api_update_install():
    d = request.get_json(silent=True) or {}
    ab_running = bool(AB.JOB.get("running"))
    if (P.JOB.get("running") or GR.REVIEW.get("running") or ab_running) and not d.get("stop_jobs"):
        return jsonify({"ok": False, "job_running": True, "error": "a job is running"}), 409
    if P.JOB.get("running"):
        P.stop_job()
    if GR.REVIEW.get("running"):
        GR.stop()
    if ab_running:
        AB.stop()
    P.log_event("update button: starting the updater")
    try:
        kind = UC.launch_updater()
    except (RuntimeError, OSError) as e:
        return err(e, 409)

    def quit_later():
        time.sleep(0.8)          # let the reply reach the browser first
        t0 = time.time()
        while (P.JOB.get("running") or GR.REVIEW.get("running") or AB.JOB.get("running")) and time.time() - t0 < 30:
            time.sleep(0.5)
        try:
            import desktop_entry
            desktop_entry.request_quit("update from the app")
        except Exception:
            os._exit(0)
    threading.Thread(target=quit_later, name="update-quit", daemon=True).start()
    return jsonify({"ok": True, "launcher": kind})


# ---------------------------------------------------------------- 1.4.0: Export audiobook
@app.get("/api/projects/<slug>/audiobook")
def api_audiobook_status(slug):
    _proj_or_404(slug)
    return jsonify(dict(AB.status(slug), ok=True))


@app.post("/api/projects/<slug>/audiobook/start")
def api_audiobook_start(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        st = AB.start(slug, d.get("from") or None, d.get("to") or None, d.get("per_vol") or AB.PER_VOL_DEFAULT,
                      allow_download=bool(d.get("allow_download")), fill=bool(d.get("fill")))
    except RuntimeError as e:
        if str(e) == "ffmpeg_needed":
            return jsonify({"ok": False, "ffmpeg_needed": True, "download_mb": AB.FFMPEG_ZIP_SIZE // (1024 * 1024),
                            "error": "ffmpeg is needed"}), 409
        return err(e, 409)
    except (TypeError, ValueError) as e:
        return err(e, 400)
    return jsonify(dict(st, ok=True))


@app.post("/api/audiobook/stop")
def api_audiobook_stop():
    AB.stop()
    return jsonify({"ok": True})


@app.post("/api/projects/<slug>/audiobook/open_folder")
def api_audiobook_open(slug):
    _proj_or_404(slug)
    try:
        return jsonify({"ok": True, "folder": AB.open_folder(slug)})
    except OSError as e:
        return err(e, 500)


@app.post("/api/projects/<slug>/export")
def api_export(slug):
    _proj_or_404(slug)
    d = request.get_json(silent=True) or {}
    try:
        res = P.export_book(slug, d.get("start_ch"), d.get("end_ch"), int(d.get("per_volume") or 0),
                            bool(d.get("fill_missing")), d.get("include_synopsis", True) is not False)
    except (ValueError, KeyError) as e:
        return err(e)
    res["ok"] = True
    res["urls"] = ["/api/exports/%s/%s" % (slug, f) for f in res["files"]]
    res["exports"] = P.list_exports(slug)
    return jsonify(res)


@app.get("/api/exports/<slug>/<path:filename>")
def api_download(slug, filename):
    try:
        d = P.EXPORTS_DIR / P.pdir(slug).name
    except ValueError:
        abort(404)
    if "/" in filename or "\\" in filename or not filename.lower().endswith(".epub"):
        abort(404)
    return send_from_directory(str(d), filename, as_attachment=True, mimetype="application/epub+zip")


# ---------------------------------------------------------------- 1.3.8: LAN log sharing (no internet)
@app.get("/api/lan/status")
def api_lan_status():
    return jsonify(dict(LAN.status(request.args.get("since", 0, type=int)), ok=True))


@app.post("/api/lan/settings")
def api_lan_settings():
    d = request.get_json(silent=True) or {}
    code = d.get("code")
    if code is not None and LAN.norm_code(code) and len(LAN.norm_code(code)) < 4:
        return err("the pairing code needs at least 4 letters or digits")
    s = LAN.save_settings(receive=d.get("receive"), code=code, send_to=d.get("send_to"))
    if s["receive"] and not s["code"]:
        s = LAN.save_settings(code=LAN.new_code())
    if s["receive"]:
        LAN.start_receiver()
    else:
        LAN.stop_receiver()
    return jsonify(dict(LAN.status(), ok=True))


@app.post("/api/lan/new_code")
def api_lan_new_code():
    LAN.save_settings(code=LAN.new_code())
    return jsonify(dict(LAN.status(), ok=True))


@app.post("/api/lan/discover")
def api_lan_discover():
    try:
        return jsonify({"ok": True, "found": LAN.discover()})
    except OSError as e:
        return err("searching the network failed: %s" % e)


@app.post("/api/lan/send")
def api_lan_send():
    d = request.get_json(silent=True) or {}
    r = LAN.send(d.get("target"), d.get("code"))
    return jsonify({"ok": True, "sent": bool(r.get("ok")), "message": r.get("message", "")})


if __name__ == "__main__":
    # 1.3.5: the source install starts like the .exe - no console window, tray icon by the clock, one instance.
    # (Before, this ran Flask in the console window, so closing that window stopped the Polisher.)
    import desktop_entry
    desktop_entry.run()
