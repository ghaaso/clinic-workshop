"""Assert release_compat's classification on synthetic migration sources and a synthetic pair of releases.

    python3 /opt/clinic-rig/deploy/vm/files/check_release_compat.py

Standard library only (it runs without Django, as release_compat does). Prints one line per case; exits 1 if any
verdict differs from the one the rollback and restore scripts rely on.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_compat as rc

HEAD = "from django.db import migrations, models\nclass Migration(migrations.Migration):\n    operations = [\n"
CASES = {
    "CreateModel": (
        "migrations.CreateModel('T', [('id', models.AutoField(primary_key=True))])",
        "additive",
    ),
    "AddIndex": ("migrations.AddIndex('T', models.Index(fields=['id'], name='ix'))", "additive"),
    "AddField nullable": (
        "migrations.AddField('T', 'a', models.IntegerField(null=True))",
        "additive",
    ),
    "AddField with a database default": (
        "migrations.AddField('T', 'd', models.IntegerField(db_default=0))",
        "additive",
    ),
    "AddField with a Python default only": (
        "migrations.AddField('T', 'b', models.IntegerField(default=0))",
        "review",
    ),
    "AddField required": ("migrations.AddField('T', 'c', models.IntegerField())", "review"),
    "AddField nullable foreign key": (
        "migrations.AddField('T', 'f', models.ForeignKey('U', null=True, on_delete=models.PROTECT))",
        "review",
    ),
    "RunSQL": ("migrations.RunSQL('select 1')", "review"),
    "RunPython": ("migrations.RunPython(migrations.RunPython.noop)", "review"),
    "AddConstraint": (
        "migrations.AddConstraint('T', models.CheckConstraint(condition=models.Q(id=1), name='ck'))",
        "review",
    ),
    "AlterField": ("migrations.AlterField('T', 'a', models.IntegerField())", "review"),
    "RemoveField": ("migrations.RemoveField('T', 'a')", "breaking"),
    "RenameField": ("migrations.RenameField('T', 'a', 'z')", "breaking"),
    "DeleteModel": ("migrations.DeleteModel('T')", "breaking"),
    "RenameModel": ("migrations.RenameModel('T', 'U')", "breaking"),
    "RemoveIndex": ("migrations.RemoveIndex('T', 'ix')", "breaking"),
    "RemoveConstraint": ("migrations.RemoveConstraint('T', 'ck')", "breaking"),
    "a starred list after a CreateModel": (
        "migrations.CreateModel('T', []),\n        *[migrations.RunSQL(s) for s in ('a',)]",
        "review",
    ),
    "SeparateDatabaseAndState with RemoveField only in state_operations": (
        "migrations.SeparateDatabaseAndState(state_operations=[migrations.RemoveField('T', 'a')])",
        "review",
    ),
    "SeparateDatabaseAndState with RemoveField in database_operations": (
        "migrations.SeparateDatabaseAndState(database_operations=[migrations.RemoveField('T', 'a')])",
        "breaking",
    ),
    "SeparateDatabaseAndState with an AddIndex in database_operations": (
        "migrations.SeparateDatabaseAndState(database_operations=[migrations.AddIndex('T', models.Index(fields=['id'], name='ix'))])",
        "review",
    ),
    "a plain name in the list": (
        "migrations.CreateModel('T', []),\n        shared_operation",
        "review",
    ),
}
failed = 0
for name, (operation, expected) in CASES.items():
    got, _ = rc.classify_source(HEAD + f"        {operation},\n    ]\n")
    failed += got != expected
    print(f"{'ok  ' if got == expected else 'FAIL'} {name:40} -> {got} (expected {expected})")


for name, src, expected in (
    (
        "operations += [...] after the list",
        HEAD
        + "        migrations.CreateModel('T', []),\n    ]\n    operations += [migrations.RemoveField('T', 'a')]\n",
        "breaking",
    ),
    (
        "operations.append(...)",
        HEAD
        + "        migrations.CreateModel('T', []),\n    ]\n    operations.append(migrations.RemoveField('T', 'a'))\n",
        "review",
    ),
):
    got, _ = rc.classify_source(src)
    failed += got != expected
    print(f"{'ok  ' if got == expected else 'FAIL'} {name:40} -> {got} (expected {expected})")


def release(root: Path, files: dict[str, str]) -> Path:
    app = root / "src" / "clinic" / "alpha"
    (app / "migrations").mkdir(parents=True)
    (app / "apps.py").write_text("class C:\n    label = 'clinic_alpha'\n", encoding="utf-8")
    for name, body in files.items():
        (app / "migrations" / f"{name}.py").write_text(body, encoding="utf-8")
    return root


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    old = release(
        base / "old", {"0001_initial": HEAD + "        migrations.CreateModel('T', []),\n    ]\n"}
    )
    new = release(
        base / "new",
        {
            "0001_initial": HEAD + "        migrations.CreateModel('T', []),\n    ]\n",
            "0002_more": HEAD + "        migrations.RemoveField('T', 'a'),\n    ]\n",
        },
    )
    squash_source = (
        "from django.db import migrations\nclass Migration(migrations.Migration):\n"
        "    replaces = [('clinic_alpha', '0001_initial'), ('clinic_alpha', '0002_more')]\n"
        "    operations = [migrations.CreateModel('T', [])]\n"
    )
    squashed = release(base / "squashed", {"0001_squashed_0002_more": squash_source})
    scenarios = {
        "database at 0002, target old release: breaking": (
            rc.compare(old, new, {("clinic_alpha", "0001_initial"), ("clinic_alpha", "0002_more")}),
            "breaking",
        ),
        "database at 0001, target old release: none": (
            rc.compare(old, new, {("clinic_alpha", "0001_initial")}),
            "none",
        ),
        "database at 0001, target NEW release (GS-15 mirror): breaking": (
            rc.compare(new, new, {("clinic_alpha", "0001_initial")}),
            "breaking",
        ),
        "database at 0002, target new release: none": (
            rc.compare(new, new, {("clinic_alpha", "0001_initial"), ("clinic_alpha", "0002_more")}),
            "none",
        ),
        "an applied migration in neither release: breaking (nobody can read it, GT-10)": (
            rc.compare(
                old, old, {("clinic_alpha", "0001_initial"), ("clinic_alpha", "0009_ghost")}
            ),
            "breaking",
        ),
        "squash: the old names are applied, the release has only the squashed file: none": (
            rc.compare(
                squashed,
                squashed,
                {("clinic_alpha", "0001_initial"), ("clinic_alpha", "0002_more")},
            ),
            "none",
        ),
        "squash: only the first replaced name is applied: breaking": (
            rc.compare(squashed, squashed, {("clinic_alpha", "0001_initial")}),
            "breaking",
        ),
        "squash: the squashed name itself is applied: none": (
            rc.compare(squashed, squashed, {("clinic_alpha", "0001_squashed_0002_more")}),
            "none",
        ),
        "a package migration absent from the target environment: review": (
            rc.compare(old, old, {("clinic_alpha", "0001_initial"), ("sessions", "0099_future")}),
            "review",
        ),
    }
    for name, (result, expected) in scenarios.items():
        got = str(result["verdict"])
        failed += got != expected
        print(f"{'ok  ' if got == expected else 'FAIL'} {name:62} -> {got} (expected {expected})")
sys.exit(1 if failed else 0)
