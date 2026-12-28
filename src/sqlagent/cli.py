"""명령줄 인터페이스.

sqlagent build-db                  Olist CSV → SQLite 적재
sqlagent ask "질문"                 자연어 질문에 답변
sqlagent check-gold                정답 SQL 점검 (API 호출 없음)
sqlagent eval [--ids ...]          골든셋 평가 실행
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from sqlagent.config import DB_PATH, PROJECT_ROOT, RAW_DATA_DIR, load_env_file


def main(argv: list[str] | None = None) -> None:
    load_env_file()
    parser = argparse.ArgumentParser(prog="sqlagent", description="검증 기반 이커머스 SQL 에이전트")
    parser.add_argument(
        "--db-path", type=Path, default=Path(os.getenv("SQLAGENT_DB_PATH", DB_PATH))
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("build-db", help="Olist CSV를 SQLite로 적재")

    ask = sub.add_parser("ask", help="자연어 질문에 답변")
    ask.add_argument("question")
    ask.add_argument("--provider", choices=("anthropic", "openai"))
    ask.add_argument("--model")
    ask.add_argument("--json", action="store_true", help="결과를 JSON으로 출력")

    sub.add_parser("check-gold", help="정답 SQL이 실행되고 검증기를 통과하는지 점검")

    ev = sub.add_parser("eval", help="골든셋 평가")
    ev.add_argument("--provider", choices=("anthropic", "openai"))
    ev.add_argument("--no-agg-guard", action="store_true", help="집계 오류 검사만 비활성화")
    ev.add_argument("--model")
    ev.add_argument("--ids", help="쉼표로 구분한 문항 ID (예: X01,X03)")
    ev.add_argument("--category", help="특정 카테고리만 실행")
    ev.add_argument("--workers", type=int, default=4)
    ev.add_argument("--out", type=Path, help="결과 저장 폴더 (기본: eval/runs/<시각>)")

    args = parser.parse_args(argv)
    {
        "build-db": _cmd_build_db,
        "ask": _cmd_ask,
        "check-gold": _cmd_check_gold,
        "eval": _cmd_eval,
    }[args.command](args)


def _cmd_build_db(args) -> None:
    from sqlagent.data.build_db import build_database

    counts = build_database(RAW_DATA_DIR, args.db_path)
    for table, count in counts.items():
        print(f"{table:<22}{count:>10,}행")
    print(f"완료: {args.db_path}")


def _cmd_ask(args) -> None:
    from sqlagent.agent import create_agent

    agent = create_agent(provider=args.provider, model=args.model, db_path=args.db_path)
    result = agent.ask(args.question)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
        return

    if result.status == "answered":
        print(f"\n{result.answer}\n")
        print(f"[SQL]\n{result.sql}\n")
        print(f"[결과] {result.result.row_count}행\n{result.result.to_markdown(max_rows=15)}\n")
    elif result.status == "declined":
        print(f"\n[답변 불가] {result.decline_reason}\n")
    else:
        print(f"\n[실패] {result.error}\n")
    for title, items in (("가정", result.assumptions), ("주의", result.warnings)):
        if items:
            print(f"[{title}]")
            print("\n".join(f"- {item}" for item in items) + "\n")
    print("[과정]")
    for i, step in enumerate(result.steps, start=1):
        print(f"{i}. {step.tool} → {step.outcome} {step.detail.splitlines()[0][:70]}")
    cost = result.usage.cost_usd(agent.llm.model)
    cost_text = f" · 추정 ${cost:.4f}" if cost is not None else ""
    print(f"\nLLM {result.usage.calls}회 호출 · {result.latency_s:.1f}초{cost_text}")


def _cmd_check_gold(args) -> None:
    from sqlagent.db import ReadOnlyDatabase
    from sqlagent.evaluation.dataset import load_cases
    from sqlagent.evaluation.runner import check_gold
    from sqlagent.guard import SQLGuard
    from sqlagent.semantic import Catalog

    db = ReadOnlyDatabase(args.db_path)
    rows = check_gold(load_cases(), db, SQLGuard(db.column_types(), Catalog.load()))
    for row in rows:
        status = "차단(오탐!)" if row["blocked"] else f"{row['rows']}행"
        issues = f" 경고: {', '.join(row['issues'])}" if row["issues"] else ""
        print(f"{row['id']:<5} {status}{issues}")
    blocked = [r["id"] for r in rows if r["blocked"]]
    print(f"\n정답 SQL {len(rows)}개 중 검증기 오탐 {len(blocked)}개 {blocked or ''}")


def _cmd_eval(args) -> None:
    from sqlagent.agent import create_agent
    from sqlagent.evaluation.dataset import load_cases
    from sqlagent.evaluation.runner import run_eval

    cases = load_cases()
    if args.ids:
        wanted = {i.strip() for i in args.ids.split(",")}
        cases = [c for c in cases if c.id in wanted]
    if args.category:
        cases = [c for c in cases if c.category == args.category]
    if not cases:
        raise SystemExit("실행할 평가 문항이 없습니다.")

    agent = create_agent(
        provider=args.provider,
        model=args.model,
        db_path=args.db_path,
        agg_guard=not args.no_agg_guard,
    )
    out_dir = args.out or PROJECT_ROOT / "eval" / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = run_eval(agent, cases, agent.db, out_dir, args.workers, model=agent.llm.model)
    print(json.dumps({k: v for k, v in summary.items() if k != "by_category"}, indent=2))
    print(f"\n리포트: {out_dir / 'report.md'}")


if __name__ == "__main__":
    main()
