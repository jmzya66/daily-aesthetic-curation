"""每日审美推送 · 主流程

执行顺序：
1. 加载配置 + 环境变量
2. 从多个图源随机抽取 3-5 张不同风格作品
3. Met / NASA 下载原图归档；Unsplash 按 API Guidelines 只热链、不落盘
4. 调用 LLM 生成每张作品的审美讲解
5. 先写归档 index.json（推送失败也保留当天记录）
6. 成功→只发邮件图文；失败→只发微信文字告警（图片一律使用图源官方直链）
7. 标记已推送，更新 INDEX.md

推送图片不依赖 git commit / CDN；归档是历史记录，不是图片的投递通道。
微信只用于失败告警，不再重复推送当日内容（Server酱 通道本就只有纯文字）。
DRY-RUN 只跑 1-5 与 7，不发任何邮件或微信（含失败告警）。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# 让 Python 找到 src 包
ROOT = Path(__file__).parent.parent.resolve()
sys.path.insert(0, str(ROOT))

from src.models import Artwork, ensure_dir  # noqa: E402
from src.fetchers import met_museum, unsplash, nasa_apod  # noqa: E402
from src.ai_commentary import generate_batch  # noqa: E402
from src.pushers.email_sender import send_email  # noqa: E402
from src.pushers.wechat_sender import send as send_wechat  # noqa: E402

# cron 的名义时刻（北京时区）。必须与 .github/workflows/daily.yml 的 cron 保持一致：
# 当前 cron 是 UTC 00:17 = 北京 08:17，改 cron 时请同步改这里，否则跨午夜判定会算错。
CRON_BJ_HOUR = 8
CRON_BJ_MINUTE = 17
# 延迟达到该小时数时发一条微信告警（平台派发异常，正常应在数分钟内）
DELAY_ALERT_HOURS = 18


# ============ 配置加载 ============

def load_config(path: str | Path = "config.yaml") -> dict[str, Any]:
    """加载 YAML 配置，环境变量优先覆盖

    CI 上通常没有 config.yaml（被 .gitignore 排除），所以所有必填项都必须有
    env 映射或代码内默认值，不能出现裸字典索引。
    """
    # 本地开发时读 .env；默认不覆盖已存在的环境变量，因此 CI 的 Secrets 优先。
    load_dotenv()
    path = Path(path)
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    else:
        print(f"[config] {path} 不存在，使用默认 + 环境变量")
        cfg = {}

    # 环境变量覆盖（白名单，未列出的变量读不到）
    env_map = {
        "llm.api_key": "LLM_API_KEY",
        "llm.base_url": "LLM_BASE_URL",
        "llm.model": "LLM_MODEL",
        "unsplash.access_key": "UNSPLASH_ACCESS_KEY",
        "nasa_apod.api_key": "NASA_API_KEY",
        "email.smtp_host": "EMAIL_SMTP_HOST",
        "email.smtp_port": "EMAIL_SMTP_PORT",
        "email.username": "EMAIL_USERNAME",
        "email.password": "EMAIL_PASSWORD",
        "email.to_addrs": "EMAIL_TO",
        "wechat.channel": "WECHAT_CHANNEL",
        "wechat.serverchan_send_key": "WECHAT_SENDKEY",
        "wechat.wecom.corpid": "WECOM_CORPID",
        "wechat.wecom.agentid": "WECOM_AGENTID",
        "wechat.wecom.corpsecret": "WECOM_CORPSECRET",
        "schedule.total_cards": "TOTAL_CARDS",
        "schedule.min_cards": "MIN_CARDS",
        "schedule.dedup_days": "DEDUP_DAYS",
        "repo.base_url": "REPO_BASE_URL",
        "debug.dry_run": "DRY_RUN",
    }
    for dotted, env_name in env_map.items():
        val = os.getenv(env_name)
        if not val:
            continue
        cur = cfg
        parts = dotted.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = val

    # EMAIL_TO 是逗号分隔的字符串，转 list；非法地址在配置层拦截，
    # 避免带着坏地址一路跑到 SMTP 才报 501。
    email_cfg = cfg.get("email")
    if isinstance(email_cfg, dict):
        if isinstance(email_cfg.get("to_addrs"), str):
            email_cfg["to_addrs"] = [
                x.strip() for x in email_cfg["to_addrs"].split(",") if x.strip()
            ]
        addrs = email_cfg.get("to_addrs")
        if isinstance(addrs, list):
            import re as _re
            valid, invalid = [], []
            for a in addrs:
                if isinstance(a, str) and _re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", a.strip()):
                    valid.append(a.strip())
                else:
                    invalid.append(a)
            if invalid:
                print(f"[config] ⚠️ 忽略 {len(invalid)} 个非法收件地址（含空格/中文标点/字段名等）")
            if valid:
                email_cfg["to_addrs"] = valid

    # DRY_RUN 字符串转 bool
    debug_cfg = cfg.get("debug")
    if isinstance(debug_cfg, dict) and isinstance(debug_cfg.get("dry_run"), str):
        debug_cfg["dry_run"] = debug_cfg["dry_run"].lower() in ("1", "true", "yes")

    # 数值型环境变量转 int，避免字符串参与算术或比较
    for section, key in (("schedule", "total_cards"), ("schedule", "min_cards"),
                         ("schedule", "dedup_days"), ("email", "smtp_port")):
        sec = cfg.get(section)
        if isinstance(sec, dict) and isinstance(sec.get(key), str):
            try:
                sec[key] = int(sec[key])
            except ValueError:
                sec.pop(key, None)

    # 微信通道：未显式配置时，按已提供的凭据自动推断
    wechat = cfg.get("wechat")
    if not isinstance(wechat, dict):
        wechat = {}
        cfg["wechat"] = wechat
    if not wechat.get("channel"):
        wc = wechat.get("wecom") or {}
        if wc.get("corpid") and wc.get("agentid") and wc.get("corpsecret"):
            wechat["channel"] = "wecom"
        elif wechat.get("serverchan_send_key"):
            wechat["channel"] = "serverchan"

    return cfg


# ============ 抓图调度 ============

def _recent_source_ids(output_dir: Path, today: str, days: int) -> set[str]:
    """收集最近 days 天归档里已推过的 (source, source_id)，用于跨天去重。

    只看今天之前的目录；读不动的归档跳过，不影响主流程。
    """
    if days <= 0:
        return set()
    try:
        cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    except Exception:
        return set()
    seen: set[str] = set()
    if not output_dir.exists():
        return seen
    for child in output_dir.iterdir():
        if not child.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", child.name):
            continue
        if not (cutoff <= child.name < today):
            continue
        arc = child / "index.json"
        if not arc.exists():
            continue
        try:
            for it in json.loads(arc.read_text(encoding="utf-8")).get("items", []):
                aw = it.get("artwork") or {}
                if aw.get("source") and aw.get("source_id"):
                    seen.add(f"{aw['source']}:{aw['source_id']}")
        except Exception as exc:
            print(f"[dedup] 读取 {arc} 失败: {exc}")
    return seen


def _clean_orphan_images(images_dir: Path, items: list[dict]) -> int:
    """删除当天目录里不被本次归档引用的 jpg（同日多次重跑会留下孤儿图）。"""
    keep = {
        Path(it["artwork"]["local_path"]).name
        for it in items
        if it.get("artwork", {}).get("local_path")
    }
    removed = 0
    for f in images_dir.glob("*.jpg"):
        if f.name in keep:
            continue
        try:
            f.unlink()
            removed += 1
        except Exception as exc:
            print(f"[clean] 删除孤儿图片失败 {f.name}: {exc}")
    if removed:
        print(f"[clean] 清理 {removed} 张不被本次归档引用的旧图")
    return removed


def pick_artworks(
    cfg: dict[str, Any], total_cards: int, exclude_ids: set[str] | None = None
) -> list[Artwork]:
    """从多个图源组合抽取 total_cards 张作品；exclude_ids 用于跨天去重"""
    artworks: list[Artwork] = []
    exclude_ids = exclude_ids or set()

    # 配额策略：每个图源至少一张，剩余随机分配
    sources = []
    if cfg.get("met_museum", {}).get("enabled", True):
        sources.append(("met", cfg.get("met_museum", {})))
    if cfg.get("unsplash", {}).get("access_key"):
        sources.append(("unsplash", cfg.get("unsplash", {})))
    if cfg.get("nasa_apod", {}).get("enabled", True):
        sources.append(("nasa", cfg.get("nasa_apod", {})))

    if not sources:
        print("[pick] 没有可用的图源")
        return []

    # 给每个图源基础配额 1，剩余 total_cards - n 个随机分配
    base = 1
    extra = max(0, total_cards - len(sources))
    weights = [base] * len(sources)
    for _ in range(extra):
        weights[random.randint(0, len(sources) - 1)] += 1

    for (name, src_cfg), n in zip(sources, weights):
        try:
            if name == "met":
                picked = met_museum.fetch(
                    department_ids=src_cfg.get("department_ids") or None,
                    max_pick=n,
                )
            elif name == "unsplash":
                picked = unsplash.fetch(
                    access_key=src_cfg.get("access_key", ""),
                    queries=src_cfg.get("queries"),
                    orientation=src_cfg.get("orientation", "landscape"),
                    per_page=src_cfg.get("per_page", 30),
                    max_pick=n,
                )
            elif name == "nasa":
                picked = nasa_apod.fetch(
                    lookback_days=src_cfg.get("lookback_days", 30),
                    max_pick=n,
                )
            else:
                continue
            if not picked:
                print(f"[pick] ⚠️ {name} 返回 0 张，该图源本次缺席")
            else:
                fresh = [a for a in picked if f"{a.source}:{a.source_id}" not in exclude_ids]
                if fresh:
                    picked = fresh
                else:
                    print(f"[pick] ⚠️ {name} 候选全在近期历史里，本次允许重复")
                print(f"[pick] {name} 抽到 {len(picked)} 张")
            artworks.extend(picked)
        except Exception as exc:
            print(f"[pick] {name} 抓取失败: {exc}")

    # 按某种策略排序：风格多样性优先
    random.shuffle(artworks)
    return artworks[:total_cards]


# ============ 主流程 ============

def _course_date() -> str:
    """返回本次课期（北京日期 YYYY-MM-DD）。

    GitHub Actions 的 schedule 派发可能延迟数小时并跨过午夜（实测 12-01 的 cron
    晚 15h57m，到北京 12-02 00:14 才跑）。若直接用运行日，前一天那课会永久缺失。
    规则：schedule 事件且运行时刻早于 cron 的北京时刻 → 说明已跨过午夜，课期归前一天；
    手动触发（workflow_dispatch）与正常时段仍用运行日。
    """
    now_bj = datetime.now(timezone(timedelta(hours=8)))
    if os.getenv("GITHUB_EVENT_NAME", "") != "schedule":
        return now_bj.strftime("%Y-%m-%d")
    cron_bj = now_bj.replace(
        hour=CRON_BJ_HOUR, minute=CRON_BJ_MINUTE, second=0, microsecond=0
    )
    if now_bj < cron_bj:
        return (now_bj - timedelta(days=1)).strftime("%Y-%m-%d")
    return now_bj.strftime("%Y-%m-%d")


def _delay_hours(date_str: str) -> float:
    """估算本次运行相对「课期 cron 名义时刻」延迟了多少小时。

    课期已按 _course_date() 回溯，所以跨午夜时算出来的是真实延迟。
    边界：若延迟超过 24h 且课期被归到当天，这里会低估，需靠告警人工复核。
    """
    now_bj = datetime.now(timezone(timedelta(hours=8)))
    try:
        nominal = datetime.strptime(date_str, "%Y-%m-%d").replace(
            hour=CRON_BJ_HOUR, minute=CRON_BJ_MINUTE, second=0, microsecond=0,
            tzinfo=timezone(timedelta(hours=8)),
        )
    except ValueError:
        return 0.0
    return (now_bj - nominal).total_seconds() / 3600


def _notify_failure(
    cfg: dict[str, Any], date_str: str, reason: str, title_prefix: str = "失败"
) -> bool:
    """失败时通过微信发一条纯文字告警；dry-run 或未配微信通道则跳过。

    成功时只发邮件图文，微信只承担告警职责，避免同一内容发两遍。
    返回是否发送成功；告警本身失败只记日志，不再找第三个通道。
    """
    if cfg.get("debug", {}).get("dry_run", False):
        print("[alert] DRY-RUN：跳过失败告警")
        return False
    if not cfg.get("wechat", {}).get("channel"):
        print("[alert] 未配置微信通道，跳过失败告警")
        return False
    title = f"【审美日课·{title_prefix}】{date_str}"
    content = f"{reason}\n\n请到仓库 Actions 查看最近一次运行的日志。"
    try:
        ok = send_wechat(
            channel=cfg["wechat"]["channel"],
            config=cfg["wechat"],
            title=title,
            content=content,
        )
        print(f"[alert] 微信告警: {'OK' if ok else 'FAIL'}")
        return bool(ok)
    except Exception as exc:
        print(f"[alert] 微信告警异常: {exc}")
        return False


def _repo_urls(base_url: str) -> tuple[str, str]:
    """从 raw.githubusercontent.com URL 推导历史归档页与项目主页"""
    prefix = "raw.githubusercontent.com/"
    if prefix not in base_url:
        return "#", "#"
    parts = base_url.split(prefix, 1)[1].strip("/").split("/")
    if len(parts) < 2:
        return "#", "#"
    user, repo = parts[0], parts[1]
    return (
        f"https://github.com/{user}/{repo}/blob/main/daily/INDEX.md",
        f"https://github.com/{user}/{repo}",
    )


def _write_archive(
    path: Path, date_str: str, theme: str, items: list[dict], pushed: bool,
    push_results: dict[str, bool] | None = None,
    alert_result: bool | None = None,
) -> None:
    """原子写归档；pushed 用于幂等，push_results / alert_result 记录真实结果"""
    archive = {
        "date": date_str,
        "theme": theme,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "pushed": pushed,
        "items": items,
    }
    if push_results is not None:
        archive["push_results"] = push_results
    if alert_result is not None:
        archive["alert_result"] = alert_result
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def run(config_path: str = "config.yaml") -> int:
    cfg = load_config(config_path)
    dry_run = cfg.get("debug", {}).get("dry_run", False)
    # 课期按「cron 名义日」算，跨午夜补发时不丢前一天（见 _course_date）
    date_str = _course_date()
    theme = _pick_theme(date_str)
    delay_h = _delay_hours(date_str)
    if os.getenv("GITHUB_EVENT_NAME", "") == "schedule" and delay_h >= DELAY_ALERT_HOURS:
        print(f"[main] ⚠️ 极端延迟：课期 {date_str} 实际延迟约 {delay_h:.1f} 小时")

    print(f"\n========== 每日审美推送 · {date_str} ==========")
    print(f"主题：{theme}")
    print(f"模式：{'DRY-RUN' if dry_run else '正式推送'}\n")

    output_dir = ROOT / cfg.get("repo", {}).get("output_dir", "daily")
    images_dir = ensure_dir(output_dir / date_str)
    archive_path = images_dir / "index.json"
    alert_result: bool | None = None  # 微信告警真实结果，None=未触发告警

    # 当日幂等：正式模式下今天已推送过就跳过，避免手动重跑重复发信
    if archive_path.exists() and not dry_run:
        try:
            prev = json.loads(archive_path.read_text(encoding="utf-8"))
            if prev.get("pushed"):
                # ::notice:: 让「跳过」在 Actions Annotations 里可见，不再静默
                print(f"::notice::课期 {date_str} 已推送过，本次跳过（幂等保护）")
                print("[main] 今日已推送，跳过（幂等保护）")
                return 0
        except Exception as exc:
            print(f"[main] 读取历史归档失败，按未推送处理: {exc}")

    # 极端延迟告警：回溯也盖不住的超长延迟，至少让你知道这课迟到了
    if not dry_run and os.getenv("GITHUB_EVENT_NAME", "") == "schedule" \
            and delay_h >= DELAY_ALERT_HOURS:
        _notify_failure(
            cfg, date_str,
            f"定时任务延迟约 {delay_h:.0f} 小时才运行，课期按 {date_str} 计。"
            f"若延迟继续扩大（超过 24 小时），可能出现漏课。",
            title_prefix="延迟",
        )

    # 1. 抓图（尽量避开最近 N 天已推过的作品）
    dedup_days = int(cfg.get("schedule", {}).get("dedup_days", 7))
    exclude_ids = _recent_source_ids(output_dir, date_str, dedup_days)
    if exclude_ids:
        print(f"[main] 最近 {dedup_days} 天已推过 {len(exclude_ids)} 张，本次尽量避开")
    artworks = pick_artworks(cfg, cfg.get("schedule", {}).get("total_cards", 4), exclude_ids)
    if not artworks:
        print("[main] 没抓到任何作品，退出")
        alert_result = _notify_failure(cfg, date_str, "本次没有抓到任何可用作品，已跳过今日推送。")
        return 1

    # 2. 归档下载：Met / NASA 落盘，Unsplash 只热链
    print(f"[main] 归档目录 {images_dir}")
    ready_artworks: list[Artwork] = []
    for aw in artworks:
        if aw.source == "met":
            aw = met_museum.download(aw, images_dir)
        elif aw.source == "unsplash":
            aw = unsplash.download(aw, images_dir)
        elif aw.source == "nasa":
            aw = nasa_apod.download(aw, images_dir)

        if aw.extra.get("delivery") == "hotlink":
            # Unsplash API Guidelines：只热链，没有本地文件，但仍是有效作品
            ready_artworks.append(aw)
            print(f"[main] {aw.source}:{aw.source_id} 使用官方热链，不落盘")
        elif aw.local_path:
            ready_artworks.append(aw)
        else:
            print(f"[main] {aw.source}:{aw.source_id} 下载失败，跳过")
    if not ready_artworks:
        print("[main] 所有图片都不可用")
        alert_result = _notify_failure(cfg, date_str, "所有图片都下载失败，已跳过今日推送。")
        return 1

    # 3. AI 生成讲解
    print(f"\n[main] 为 {len(ready_artworks)} 张作品生成讲解")
    llm_cfg = cfg.get("llm", {})
    commentaries = generate_batch(
        artworks=[asdict(a) for a in ready_artworks],
        api_key=llm_cfg.get("api_key", ""),
        base_url=llm_cfg.get("base_url", "https://api.deepseek.com/v1"),
        model=llm_cfg.get("model", "deepseek-chat"),
        theme=theme,
        date_str=date_str,
    )
    items = []
    for aw, comm in zip(ready_artworks, commentaries):
        items.append({"artwork": asdict(aw), "commentary": comm, "cid": f"img_{aw.stable_key()}"})
        print(f"  · [{aw.source}] {aw.title[:30]}... 已生成")

    # 4. 先落归档：推送失败也不会丢当天记录
    # dry-run 只验证流程，不应覆盖当天真实的 pushed / push_results / alert_result。
    dry_preserved = None
    if dry_run and archive_path.exists():
        try:
            prev_arc = json.loads(archive_path.read_text(encoding="utf-8"))
            dry_preserved = {
                k: prev_arc[k] for k in ("pushed", "push_results", "alert_result")
                if k in prev_arc
            }
        except Exception as exc:
            print(f"[main] 读取既有归档失败，dry-run 将写全新标记: {exc}")
    _write_archive(archive_path, date_str, theme, items, pushed=False)
    if dry_preserved:
        _write_archive(archive_path, date_str, theme, items, **dry_preserved)
        print(f"[main] dry-run 已保留当天原有推送标记 {list(dry_preserved)}")
    print(f"[main] 归档已写入 {archive_path}")
    _clean_orphan_images(images_dir, items)

    # 4.5 张数下限：低于阈值时不发残缺内容。dry-run 只告警，便于排查图源。
    min_cards = cfg.get("schedule", {}).get("min_cards", 3)
    if len(items) < min_cards:
        print(f"[main] ⚠️ 今日仅 {len(items)} 张可用作品（阈值 {min_cards}），图源可能有缺失")
        if not dry_run:
            print("[main] 为避免推送残缺内容，跳过邮件并以失败退出")
            _update_index(output_dir, date_str, theme, len(items))
            alert_result = _notify_failure(
                cfg, date_str,
                f"今日仅 {len(items)} 张可用作品（阈值 {min_cards}），已跳过推送。",
            )
            _write_archive(archive_path, date_str, theme, items, pushed=False,
                           alert_result=alert_result)
            return 1

    # 5. 推送：成功只发邮件图文；失败由微信发文字告警（见 _notify_failure）
    if dry_run:
        print("\n[main] DRY-RUN：跳过邮件与微信推送（含失败告警）")
    else:
        archive_url, project_url = _repo_urls(cfg.get("repo", {}).get("base_url", ""))
        push_results: dict[str, bool] = {}

        if cfg.get("email", {}).get("enabled", True):
            print("\n[main] 推送邮件")
            ok = send_email(
                artworks_with_commentary=items,
                date_str=date_str,
                theme=theme,
                smtp_config=cfg.get("email", {}),
                archive_url=archive_url,
                project_url=project_url,
            )
            push_results["email"] = bool(ok)
            print(f"[main] 邮件结果: {'OK' if ok else 'FAIL'}")
            if not ok:
                print("::error::email 邮件推送失败，已发微信告警；当天归档已保留")
                alert_result = _notify_failure(cfg, date_str, "邮件推送失败，今日图集未送达。请查看 Actions 日志。")
        else:
            print("[main] 邮件通道未启用，今日不推送内容")

        # 让失败在 Actions Annotations 里可见，但不改退出码：
        # job 失败会跳过后面的 git commit，当天归档就丢了。
        failed = [name for name, ok in push_results.items() if not ok]
        if failed:
            print(f"[main] ⚠️ 本次有推送失败：{', '.join(failed)}（详见 Annotations）")

        _write_archive(archive_path, date_str, theme, items,
                       pushed=True, push_results=push_results, alert_result=alert_result)

    # 6. 更新 INDEX.md（最近 7 天）
    _update_index(output_dir, date_str, theme, len(items))

    print("\n[main] ✅ 全部完成")
    return 0


def _pick_theme(date_str: str) -> str:
    """根据日期选一个主题（轮换 7 天）"""
    themes = [
        "今日看构图：注意画面元素的『视觉重量』与『留白节奏』。",
        "今日看色彩：留意色温冷暖的对比，以及你第一眼被什么颜色吸引。",
        "今日看光影：想象光源方向，思考艺术家如何『用暗托亮』。",
        "今日看质感：试试观察『笔触』『材质』『颗粒感』。",
        "今日看情绪：闭上眼回想这张图，它让你感到什么？",
        "今日看细节：找一处容易被忽略的角落，那里藏着作者的签名。",
        "今日看历史：了解一下作品的创作年代与同时代发生了什么。",
    ]
    try:
        weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()
        return themes[weekday]
    except Exception:
        return themes[0]


def _update_index(output_dir: Path, today: str, theme: str, count: int) -> None:
    """在 daily/ 根目录写一个 INDEX.md 记录最近 7 天"""
    index_path = output_dir / "INDEX.md"
    line = f"- **{today}** · {theme}（{count} 张）"
    history: list[str] = []
    if index_path.exists():
        content = index_path.read_text(encoding="utf-8")
        # 提取已有行，并去掉同一天的旧记录（当日重跑不产生重复行）
        history = [
            l for l in content.splitlines()
            if l.startswith("- ") and not l.startswith(f"- **{today}**")
        ]
    history.insert(0, line)

    # 按日期倒序：回溯补发（如 12-02 凌晨补 12-01）时，新行不应插到更晚日期之前
    def _line_date(l: str) -> str:
        m = re.match(r"- \*\*(\d{4}-\d{2}-\d{2})\*\*", l)
        return m.group(1) if m else ""

    history = sorted(history, key=_line_date, reverse=True)[:7]
    body = "# 每日审美日课 · 最近 7 天\n\n" + "\n".join(history) + "\n"
    index_path.write_text(body, encoding="utf-8")


# ============ CLI ============

def main() -> None:
    parser = argparse.ArgumentParser(description="每日审美推送")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只生成文件，不推送")
    args = parser.parse_args()

    # 命令行 --dry-run 强制覆盖
    if args.dry_run:
        os.environ["DRY_RUN"] = "true"

    sys.exit(run(args.config))


if __name__ == "__main__":
    main()