#!/usr/bin/env python3
"""Measure synthetic dispatch PDFs through the bounded production renderer."""

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path


def sample_note(rows=1):
    """Generate deterministic synthetic report data without a database."""
    return {
        "header": {
            "title": "发运单",
            "note_no": "PDF-ACCEPTANCE",
            "owner_name": "验收货主",
            "customer_name": "测试客户",
            "customer_addr": "合成测试地址",
            "remark": '<img src="https://invalid.example/secret">文字不能成为资源',
            "date": "2026-09-06",
        },
        "items": [
            {
                "sku_code": f"ROW-{index:04d}",
                "sku_name": "中文长商品名称" * 5,
                "spec": "验收规格",
                "qty": Decimal("2"),
                "uom": "件",
                "price": Decimal("9.50"),
                "amount": Decimal("19.00"),
                "piece_qty": 1,
            }
            for index in range(rows)
        ],
        "is_preview": False,
        "total_amount": Decimal("19.00") * rows,
        "total_amount_upper": "合成金额",
    }


def worker(rows, output):
    import resource

    os.environ.setdefault("APP_ENV", "test")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "wmsmaster.settings")
    import django

    django.setup()
    import weasyprint
    from django.conf import settings
    from django.template.loader import render_to_string

    from allapp.reports.pdf_rendering import render_pdf

    started = time.monotonic()
    html = render_to_string("reports/dispatch_note.html", {"note": sample_note(rows)})
    pdf = render_pdf(html)
    output.write_bytes(pdf)
    print(
        json.dumps(
            {
                "rows": rows,
                "input_html_bytes": len(html.encode()),
                "pdf_bytes": len(pdf),
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "peak_rss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                "web_process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "renderer_memory_bytes": settings.PDF_MEMORY_BYTES,
                "renderer_cpu_seconds": settings.PDF_CPU_SECONDS,
                "renderer_timeout_seconds": settings.PDF_TIMEOUT_SECONDS,
                "renderer_concurrency_per_container": 1,
                "weasyprint": weasyprint.__version__,
                "python": platform.python_version(),
                "status": "MEASURED",
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", type=int)
    args = parser.parse_args()
    if args.worker is not None:
        worker(args.worker, args.output)
        return 0
    args.output.mkdir(parents=True, exist_ok=False)
    report = {
        "risk": "R-PDF-RESOURCE",
        "risk_status": "REVIEW_REQUIRED",
        "production_limits_implemented": True,
        "scope": "synthetic local measurement; not a production capacity or DoS guarantee",
        "samples": [],
    }
    for rows in (1, 100, 1000):
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--worker",
                    str(rows),
                    "--output",
                    str(args.output / f"dispatch-{rows}.pdf"),
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            (args.output / f"dispatch-{rows}.log").write_text(result.stderr)
            sample = (
                json.loads(result.stdout)
                if result.returncode == 0
                else {
                    "rows": rows,
                    "status": "FAIL",
                    "exit_code": result.returncode,
                }
            )
        except subprocess.TimeoutExpired:
            sample = {"rows": rows, "status": "TEST_TIMEOUT", "limit_seconds": 180}
        report["samples"].append(sample)
        (args.output / "measurement.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if all(row["status"] == "MEASURED" for row in report["samples"]) else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
