import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "examples/09_existing_database_append.py",
            "已有契约主键",
        ),
        (
            "examples/10_existing_database_repartition.py",
            "源/目标行数: 4 4",
        ),
        (
            "skills/iosql-usage/examples/09_existing_database_append.py",
            "已有契约主键",
        ),
        (
            "skills/iosql-usage/examples/10_existing_database_repartition.py",
            "源/目标行数: 4 4",
        ),
        (
            "examples/13_streaming_ordered_query.py",
            "按 open_time 排序:",
        ),
        (
            "skills/iosql-usage/examples/13_streaming_ordered_query.py",
            "按 open_time 排序:",
        ),
        (
            "examples/18_save_as_compare_engines.py",
            "另存完成，源库保留 20000 行，目标 20000 行",
        ),
        (
            "skills/iosql-usage/examples/18_save_as_compare_engines.py",
            "另存完成，源库保留 20000 行，目标 20000 行",
        ),
    ],
)
def test_example_is_self_contained(tmp_path, script, expected):
    env = dict(os.environ)
    for name in [
        "IOSQL_EXISTING_URI",
        "IOSQL_EXISTING_TABLE",
        "IOSQL_SOURCE_URI",
        "IOSQL_TARGET_URI",
    ]:
        env.pop(name, None)
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join(
        value
        for value in [str(PROJECT_ROOT), existing_pythonpath]
        if value
    )

    isolated = tmp_path / Path(script).name
    shutil.copy2(PROJECT_ROOT / script, isolated)
    result = subprocess.run(
        [sys.executable, str(isolated)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
