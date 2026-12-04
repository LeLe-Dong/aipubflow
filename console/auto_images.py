#!/usr/bin/env python3
"""按文章内容自动配 5—8 张可授权且跨文章不重复的图片。

由写作 agent 在 prepare 之前调用，也可以在控制台推送前兜底调用。
只处理还没有正文图的任务；已有图就跳过，避免重复插入。
真实来源包括 Pixabay、Unsplash、Pexels、Openverse 与 Wikimedia Commons；
默认使用本地代码绘制插图（不调用生图模型）；也可选择真实图库或旧 AI 手绘模式。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402 - 复用平台已经验证过的图库与插图逻辑
import image_history  # noqa: E402


def record_stage(job_path: Path, max_images: int,
                 status: str = "completed", error: str = "",
                 backend: str = "real_only") -> str:
    """只记录真实图阶段的完成状态，不再调用旧生图脚本。"""
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job.setdefault("image_policy", {})["inline_max_images"] = 8
        job_path.write_text(
            json.dumps(job, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    except (OSError, ValueError):
        pass
    try:
        detail = "backend=%s;count=%d;required=5-8" % (backend, max_images)
        if error:
            detail += ";error=" + error[:160]
        r = subprocess.run(
            [app.PYTHON, str(app.PIPELINE / "pipeline_job.py"), "stage",
             "--job", str(job_path), "--name", "illustrations",
             "--status", status, "--detail", detail],
            capture_output=True, text=True, timeout=30)
        return ((r.stdout or "") + (r.stderr or ""))[-800:]
    except Exception as e:
        return "记录配图阶段失败：%s" % str(e)[:120]


def repair_existing_images(article: Path, job_dir: Path,
                           history=None) -> dict:
    """移除历史坏图：验证失败的网络加载页不能继续留在正文。"""
    map_path = job_dir / "image-map.json"
    try:
        mapping = json.loads(map_path.read_text(encoding="utf-8"))
    except Exception:
        return {"removed": 0, "checked": 0, "errors": []}
    entries = mapping.get("images") or []
    try:
        job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    except Exception:
        job = {}
    topic = job.get("topic") or ""
    bodies = {
        s.get("heading"): s.get("body") or ""
        for s in app.article_sections(article)
    }
    keep, removed, errors = [], [], []
    query_counts = {}
    for entry in entries:
        query = str(entry.get("query") or "").strip().lower()
        if query:
            query_counts[query] = query_counts.get(query, 0) + 1
    checked = 0
    for entry in entries:
        rel = entry.get("file") or ""
        verdict = entry.get("content_verdict") or {}
        query = str(entry.get("query") or "").strip().lower()
        if query and query_counts.get(query, 0) > 1:
            removed.append(rel)
            continue
        path = job_dir / rel
        if history is not None and path.is_file():
            duplicate, _fp = history.seen_blob(
                path.read_bytes(), exclude_run_id=job.get("run_id") or "")
            if duplicate:
                removed.append(rel)
                continue
        if verdict.get("usable") is True:
            keep.append(entry)
            continue
        if not path.is_file():
            removed.append(rel)
            continue
        verdict = app.image_content_verdict(
            path.read_bytes(),
            "%s %s %s %s" % (
                topic, entry.get("heading") or "", entry.get("alt") or "",
                bodies.get(entry.get("heading") or "", "")[:500]))
        checked += 1
        if verdict.get("usable") is True or verdict.get("kind") == "unknown":
            entry["content_verdict"] = verdict
            keep.append(entry)
        else:
            removed.append(rel)
    if removed:
        text = article.read_text(encoding="utf-8")
        for rel in removed:
            text = re.sub(
                r"(?m)^!\[[^\]]*\]\(%s\)\s*\n(?:\s*\n)?(?:图：.*\n)?" %
                re.escape(rel),
                "",
                text,
            )
        article.write_text(text.rstrip() + "\n", encoding="utf-8")
        app.update_image_source_notes(article, keep, merge_existing=False)
    if checked or removed:
        mapping["images"] = keep
        mapping["repair"] = {
            "removed": removed, "checked": checked, "errors": errors[:5],
        }
        map_path.write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    return {"removed": len(removed), "checked": checked, "errors": errors[:5]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True, help="job.json 或其所在目录")
    ap.add_argument("--max", type=int, default=0,
                    help="0=按文章有效小节自动决定，最多 5 张")
    args = ap.parse_args()

    job_path = Path(args.job).resolve()
    if job_path.is_dir():
        job_path = job_path / "job.json"
    job_dir = job_path.parent
    article = job_dir / "article.md"
    imgs_dir = job_dir / "imgs"
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(json.dumps({"status": "skipped", "reason": "job.json 读取失败：%s" % str(e)[:100]},
                         ensure_ascii=False))
        return 0

    if not article.is_file():
        print(json.dumps({"status": "skipped", "reason": "article.md 还不存在"},
                         ensure_ascii=False))
        return 0
    requested_mode = str(((job.get("image_policy") or {}).get("illustration_mode"))
                         or "code_agent").strip().lower()
    mode = requested_mode
    hybrid_backend = "hybrid" if mode == "hybrid" else "real_only"
    if mode == "hybrid":
        generator = (app.HERE / "skills" / "wechat-code-illustrator"
                     / "scripts" / "generate_code_illustrations.py")
        if generator.is_file():
            # Hybrid starts with a coherent pixel-art set, then adds real
            # licensed photos for shop, receipt and public-space sections.
            subprocess.run(
                [app.PYTHON, str(generator), "--job", str(job_path), "--agent"],
                capture_output=True, text=True, timeout=1900)
        mode = "real"
        args.max = max(7, int(args.max or 0))
    if mode in ("code", "code_local", "code_manga", "code_agent"):
        generator = (app.HERE / "skills" / "wechat-code-illustrator"
                     / "scripts" / "generate_code_illustrations.py")
        if generator.is_file():
            cmd = [app.PYTHON, str(generator), "--job", str(job_path)]
            if mode == "code_agent":
                cmd.append("--agent")
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=1900)
            lines = [line.strip() for line in (proc.stdout or "").splitlines()
                     if line.strip().startswith("{")]
            payload = lines[-1] if lines else json.dumps({
                "status": "error",
                "error": ((proc.stdout or "") + (proc.stderr or ""))[-500:],
            }, ensure_ascii=False)
            print(payload)
            return 0
    if mode == "handraw":
        generator = (app.HERE / "skills" / "wechat-handraw-illustrator"
                     / "scripts" / "generate_handraw.py")
        if generator.is_file():
            proc = subprocess.run(
                [app.PYTHON, str(generator), "--job", str(job_path)],
                capture_output=True, text=True, timeout=1800)
            lines = [line.strip() for line in (proc.stdout or "").splitlines()
                     if line.strip().startswith("{")]
            payload = lines[-1] if lines else json.dumps({
                "status": "error",
                "error": ((proc.stdout or "") + (proc.stderr or ""))[-500:],
            }, ensure_ascii=False)
            print(payload)
            return 0
    history = image_history.ImageHistory().acquire()

    repair = repair_existing_images(article, job_dir, history=history)
    stats = app.article_stats(article)
    sections = app.article_sections(article)
    target = (max(5, min(8, args.max)) if args.max > 0 else
              app.desired_image_count(sections, int(stats.get("chars") or 0)))
    if target <= 0:
        detail = record_stage(job_path, 0, status="skipped",
                              error="没有有效小节", backend=hybrid_backend)
        print(json.dumps({"status": "skipped", "reason": "没有可配图的小节",
                          "stage": detail[-200:]}, ensure_ascii=False))
        return 0
    existing = int(stats.get("images") or 0)
    if existing >= target:
        complete = 5 <= existing <= 8
        detail = record_stage(
            job_path, existing, status="completed" if complete else "failed",
            error="" if complete else "正文真实图片数量不在 5—8 张",
            backend=hybrid_backend)
        print(json.dumps({"status": "completed" if complete else "error",
                          "reason": "正文已有符合数量要求的配图" if complete
                          else "正文图片数量不在 5—8 张",
                          "images": existing, "stage": detail[-200:]},
                         ensure_ascii=False))
        return 0
    remaining = max(0, target - existing)

    vertical = job.get("vertical") or job.get("account_vertical") or "pet"
    slots = app.distribute_image_slots(sections, remaining)
    chosen = app.section_queries(job.get("topic") or "", slots, remaining,
                                 vertical=vertical, use_model=True)
    if not chosen:
        detail = record_stage(job_path, existing, status="failed",
                              error="没有可配图的小节",
                              backend=hybrid_backend)
        print(json.dumps({"status": "error", "reason": "没有可配图的小节",
                          "stage": detail[-200:]}, ensure_ascii=False))
        return 0

    entries, errors, used, picked, traces = [], [], set(), [], []
    for i, s in enumerate(chosen):
        pick, _v, ranked = None, {}, []
        attempted = []
        for query in (s.get("queries") or [s["query"]])[:2]:
            r = app.image_search(
                query, "", per=16,
                cn_query=s.get("heading") or job.get("topic") or "",
                include_social=False)
            attempted.append({
                "query": query, "tried": r.get("tried") or [],
                "items": len(r.get("items") or []),
                "errors": r.get("errors") or ([r["error"]] if r.get("error") else []),
            })
            current = [it for it in app.rank_images(r.get("items") or [], query)
                       if it.get("full") and it.get("id") not in used
                       and not history.seen_candidate(it)
                       and it.get("auto_use") is not False
                       and not it.get("requires_permission")]
            if current:
                ranked = current[:6]
                candidate, vision = app.pick_section_image(
                    {**s, "query": query}, ranked)
                if candidate:
                    pick, _v, s["query"] = candidate, vision, query
                    break
            if r.get("error") and not (r.get("items") or []):
                errors.append("%s: %s" % (query, r["error"]))
        traces.append({"heading": s["heading"], "attempts": attempted,
                       "shortlisted": len(ranked)})
        if not pick:
            errors.append("%s: 没有通过主体和跨文章去重验收的真实图"
                          % s["query"])
            continue
        downloaded = None
        chosen_pick = pick
        for attempt_item in [pick] + [x for x in ranked if x is not pick][:2]:
            used.add(attempt_item.get("id"))
            p = {
                "id": attempt_item.get("id"), "url": attempt_item.get("full"),
                "source": attempt_item.get("source"), "author": attempt_item.get("author"),
                "license": attempt_item.get("license"), "link": attempt_item.get("link"),
                "download_location": attempt_item.get("download_location") or "",
                "heading": s["heading"], "alt": s.get("alt") or s["heading"],
                "query": s["query"],
                "context": "%s %s %s" % (
                    job.get("topic") or "", s.get("heading") or "",
                    "搜索目标：%s。%s" % (
                        s["query"], (s.get("body") or "")[:500])),
            }
            try:
                entry = app.download_pick_image(p, imgs_dir, i)
                image_path = job_dir / entry["file"]
                blob = image_path.read_bytes()
                duplicate, fp = history.seen_blob(blob)
                if duplicate:
                    try:
                        image_path.unlink()
                    except OSError:
                        pass
                    errors.append("%s: 历史文章已使用过同一张图片" % s["query"])
                    continue
                entry.update(fp)
                history.remember(fp, attempt_item, job, entry["file"])
                history.save()
                downloaded = entry
                chosen_pick = attempt_item
                break
            except Exception as exc:
                errors.append("%s: %s" % (s["query"], str(exc)[:100]))
        if downloaded:
            downloaded["heading"] = s["heading"]
            downloaded["alt"] = p["alt"]
            downloaded["query"] = s["query"]
            downloaded["context"] = p["context"]
            downloaded["reason"] = _v.get("reason") or ""
            downloaded["source"] = chosen_pick.get("source") or ""
            downloaded["author"] = chosen_pick.get("author") or ""
            downloaded["license"] = chosen_pick.get("license") or ""
            downloaded["link"] = chosen_pick.get("link") or ""
            downloaded["preview_only"] = bool(chosen_pick.get("_preview_only"))
            downloaded["original_dimensions"] = (
                "%sx%s" % (chosen_pick.get("original_width"),
                           chosen_pick.get("original_height"))
                if chosen_pick.get("original_width") else "")
            entries.append(downloaded)
            picked.append({"heading": s["heading"], "query": s["query"],
                           "reason": _v.get("reason") or ""})
        else:
            errors.append("%s: 真实图下载或内容验收失败" % s["query"])

    inserted = 0
    if entries:
        res = app.insert_images_at_sections(article, entries)
        inserted = res.get("inserted") or 0
        old_mapping = {}
        try:
            old_mapping = json.loads(
                (job_dir / "image-map.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        old_images = (old_mapping.get("images")
                      if isinstance(old_mapping.get("images"), list) else [])
        mapping = {
            "images": old_images + [{
                "file": e.get("file"), "heading": e.get("heading"),
                "query": e.get("query"), "reason": e.get("reason"),
                "source": e.get("source"), "author": e.get("author"),
                "license": e.get("license"), "link": e.get("link"),
                "ai_provider": e.get("ai_provider"),
                "ai_model": e.get("ai_model"),
                "preview_only": e.get("preview_only"),
                "original_dimensions": e.get("original_dimensions"),
                "sha256": e.get("sha256"),
                "dhash": e.get("dhash"),
                "content_verdict": e.get("content_verdict"),
                "context": e.get("context"),
                "vertical": vertical,
            } for e in entries],
            "vertical": vertical,
            "target_count": target,
            "search_trace": (old_mapping.get("search_trace") or []) + traces,
        }
        try:
            (job_dir / "image-map.json").write_text(
                json.dumps(mapping, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError:
            pass
    final_count = existing + inserted
    complete = 5 <= final_count <= 8
    detail = record_stage(
        job_path, final_count, status="completed" if complete else "failed",
        error="" if complete else "真实图片不足 5—8 张",
        backend=hybrid_backend)
    status = "completed" if complete else "error"
    print(json.dumps({
        "status": status,
        "inserted": inserted,
        "existing": existing,
        "sections": picked or [{"heading": s["heading"], "query": s["query"],
                                "reason": ""} for s in chosen],
        "errors": errors[:5],
        "repair": repair,
        "final_count": final_count,
        "required_range": [5, 8],
        "error": None if complete else (
            "真实图片数量为 %d，未达到 5—8 张要求" % final_count),
        "stage": detail[-300:],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
