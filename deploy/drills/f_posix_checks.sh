#!/usr/bin/env bash
# Drill (f): POSIX checks the Windows development loop could not run.
# Run from Git Bash on the owner's PC, with the staging VM up and provisioned and a commit deployed:
#
#     bash deploy/drills/f_posix_checks.sh                 # all five checks
#     F_CHECKS="1 3" bash deploy/drills/f_posix_checks.sh  # a subset
#
# Checks (each states PASS / FAIL / INFO with raw evidence in docs/tasks/staging-rig/evidence/):
#   1  documents cleanup against REAL symlinks and hard links on ext4/Linux      (G03-17)
#   2  file permissions on the documents root, its children, and the env files
#   3  TEMPORARY revoke as a NON-owner, on a scratch database                    (G02-19)
#   4  privilege audit of the real clinic database + a live cross-document write (G00-10, G02-21)
#   5  advisory-lock hashtext 32-bit collision, concretely                       (G02-20)
#
# Everything is synthetic and local. The only writes are: files under a throw-away directory inside the
# documents root (removed afterwards), a scratch database and roles (dropped afterwards), and database
# rows that are always ROLLED BACK. Nothing is committed to the clinic database by this drill.
# INFO means "could not run / observation": neither a pass nor a fail, and listed under "did not prove".
set -uo pipefail
# shellcheck disable=SC1091
source "$(dirname "$0")/../lib/common.sh"

DRILL_DIR="$(cd "$(dirname "$0")" && pwd)"
HELPERS="$DRILL_DIR/f_posix"
VMDIR=/opt/clinic-rig/deploy/drills/f_posix
DOCS_ROOT=/var/lib/clinic/documents
CHECKS="${F_CHECKS:-1 2 3 4 5}"
SCR=drill_f_scratch; RT=drill_f_rt; MIG=drill_f_mig; GRP=drill_f_grp
wants() { case " $CHECKS " in *" $1 "*) return 0 ;; esac; return 1; }

# ---- VM access ------------------------------------------------------------------------------
# psql as the PostgreSQL superuser; SQL on stdin; extra psql flags as arguments after the database.
pg() { local db="$1"; shift; vm_ssh "cd /tmp && timeout 300 sudo -n -u postgres psql -X -q -P pager=off $* -d $db"; }
# psql -f a shipped .sql file (unaligned, '|' separated, headers kept, no row-count footer by default).
pgfile() { local flags="${3:--A -F '|' -P footer=off}"; vm_ssh "cd /tmp && timeout 600 sudo -n -u postgres psql -X -q -P pager=off $flags -d $1 -f $VMDIR/$2" </dev/null; }
# a helper script through the application wrapper (user clinic, production settings, runtime role)
py() { local script="$1"; shift; vm_ssh "timeout 900 clinic-python $VMDIR/$script $*" </dev/null; }
rv() { printf '%s\n' "$1" | sed -n "s/^RESULT:$2=//p" | head -1; } # RESULT:key=value lines

# A REAL login (not SET ROLE from a superuser) as a scratch role or as the clinic runtime role; SQL on
# stdin. Falls back to SET ROLE when the login is refused, and says so in the output.
as_scratch() { # role, then SQL on stdin
  local role="$1" sql out; sql="$(cat)"
  out="$(printf '%s\n' "$sql" | vm_ssh "PGPASSWORD=$SCRATCH_PW psql -X -q -At -h 127.0.0.1 -U $role -d $SCR" 2>&1)"
  if printf '%s' "$out" | grep -q 'FATAL\|could not connect\|connection to server'; then
    out="(real login as $role failed, so this ran as the superuser after SET ROLE; membership tests are then not meaningful)"$'\n'"$(printf 'SET ROLE %s;\n%s\n' "$role" "$sql" | pg "$SCR" -At 2>&1)"
  fi
  printf '%s\n' "$out"
}
as_runtime() { # SQL on stdin; real login as clinic_runtime with the password from /etc/clinic/web.env (read by root on the VM, never printed)
  local sql out; sql="$(cat)"
  out="$(printf '%s\n' "$sql" | vm_ssh "sudo -n bash -c 'set -a; . /etc/clinic/web.env; set +a; PGPASSWORD=\$CLINIC_DB_RUNTIME_PASSWORD exec psql -X -q -At -h \$CLINIC_DB_HOST -p \$CLINIC_DB_PORT -U \$CLINIC_DB_RUNTIME_USER -d \$CLINIC_DB_NAME'" 2>&1)"
  if printf '%s' "$out" | grep -q 'FATAL\|could not connect\|connection to server'; then
    out="(real login as clinic_runtime failed, so this ran as the superuser after SET ROLE)"$'\n'"$(printf 'SET ROLE clinic_runtime;\n%s\n' "$sql" | pg clinic -At 2>&1)"
  fi
  printf '%s\n' "$out"
}

record_helper() { # label, output of a VM helper: turn @@PASS@@/@@FAIL@@/@@INFO@@ lines into results, keep the evidence
  local label="$1" out="$2" line
  while IFS= read -r line; do
    case "$line" in
      '@@PASS@@ '*) result_pass "${line#@@PASS@@ }" ;;
      '@@FAIL@@ '*) result_fail "${line#@@FAIL@@ }" ;;
      '@@INFO@@ '*) result_info "${line#@@INFO@@ }" ;;
    esac
  done <<< "$out"
  printf '%s\n' "$out" | result_block "$label"
}
verdicts_in() { printf '%s\n' "$1" | grep -c '^@@\(PASS\|FAIL\)@@' || true; }

AUDIT_OUT=""
audit() { # tag, sql file, what it judges: run an audit file, count FLAG rows, record
  local tag="$1" file="$2" what="$3" n errs sample notes
  AUDIT_OUT="$(pgfile clinic "$file" 2>&1)"
  errs="$(printf '%s\n' "$AUDIT_OUT" | grep -c 'ERROR:' || true)"
  n="$(printf '%s\n' "$AUDIT_OUT" | grep -c 'FLAG:' || true)"
  notes="$(printf '%s\n' "$AUDIT_OUT" | grep -c '|note:' || true)"
  sample="$(printf '%s\n' "$AUDIT_OUT" | grep 'FLAG:' | head -4 | cut -c1-220 | tr '\n' ';' | tr -s ' ')"
  printf '%s\n' "$AUDIT_OUT" | result_block "**$tag** $what (\`psql -f $file\` as postgres in database clinic; flagged rows end in FLAG:, decisions in note:)"
  if [ "$errs" -gt 0 ]; then result_info "$tag: $errs SQL error(s) while evaluating $what; the rows that did run are in the block"; fi
  if [ "$n" -gt 0 ]; then
    result_fail "$tag: $n flagged row(s) in $what: $sample"
  elif [ "$errs" -eq 0 ]; then
    result_pass "$tag: no flagged rows in $what ($notes note row(s) to review)"
  fi
}

# ---- begin ----------------------------------------------------------------------------------
results_begin f_posix_checks "Drill (f): POSIX checks the Windows loop could not run"

PROVED='When a check ran (an INFO line saying it could not run means it did not), this drill established, on the real Debian 12 / ext4 / PostgreSQL 17 staging VM and against the application deployed there: (1) what documents.services.cleanup_expired actually does with real symlinks (to a file, to a directory, as a shard directory, as the root), real hard links, odd file names and entry types, aged and fresh files, attached objects, and unreadable or read-only directories, set against what the Windows-run tests assumed; (2) the owner, group and mode of the provisioned documents root, of what the application creates in it, and of the environment files, plus who can and cannot read them; (3) that the TEMPORARY-revoke check in operations 0002 fails closed when the migrator does not own the database (the real restrict function was run as a non-owner on a scratch database) and works when it does, and the runtime role cannot create temporary tables in the real database; (4) a point-in-time privilege audit of every table, view, sequence and function in the real clinic database plus a live test of whether the database stops the runtime role from appending ledger rows to another posting'"'"'s document; (5) two distinct strings with equal hashtext in the shapes the application locks on, and whether a lock held on one of them blocks the other.'
NOT_PROVED='Not proved: anything about hardware, other file systems, network or encrypted mounts, SELinux/AppArmor, or kernels other than this VM'"'"'s defaults. The cleanup ran under clinic-python (systemd-run, no ProtectSystem, no PrivateTmp), not under the clinic-cleanup.service sandbox or its timer, so path visibility inside that sandbox was not exercised. Time-of-check/time-of-use windows (lstat then chmod then unlink) and concurrency between cleanup, upload and attach were not exercised. An attacker who can plant links already runs as the application user or root; these checks show what the code does with such links, not that an outside attacker can create them. G02-19 used scratch roles and a scratch database; the real database'"'"'s owner path is evidenced by its owner and ACL, not by re-running the migration. The G02-21 demonstration emulates "an earlier committed posting" inside one rolled-back transaction and covers journal lines and journals, not stock movements (which need item, batch, scope, layer and balance rows). The audit is a snapshot of a freshly migrated database; it says nothing about restore, upgrade, or grants made later. For G02-20 the committed_db 15-second lock timeout under a genuinely stuck thread is a test-only item that needs a stuck-thread pytest run with the development dependencies and was NOT run; the application path through run_command with colliding idempotency keys was not driven end to end. Checks reported as INFO could not run and prove nothing either way.'

if ! vm_ssh true </dev/null 2>/dev/null; then
  result_info "the VM is not reachable over ssh; no check could run (start it with deploy/host/rig.sh up and provision it)"
  results_end "$PROVED" "$NOT_PROVED"; exit 1
fi

preflight_ok=1
vm_ssh bash -s <<'REMOTE' 2>&1 | result_block '**Environment** (VM, versions, wrappers, deployed commit)'
set +e
echo "# host";  uname -srm; . /etc/os-release; echo "$PRETTY_NAME"
echo "# postgres"; sudo -n -u postgres psql -Atc "select version()"
echo "# wrappers"; command -v clinic-python clinic-manage clinic-manage-migrate
echo "# deployed commit"; sudo -n cat /srv/clinic/app/RELEASE 2>&1; cat /var/lib/clinic/release.txt 2>&1
echo "# applied operations 0002"; sudo -n -u postgres psql -Atd clinic -c "select app||'.'||name from django_migrations where app='clinic_operations' order by id" 2>&1
echo "# fs of the documents root"; findmnt -T /var/lib/clinic/documents -o TARGET,SOURCE,FSTYPE,OPTIONS 2>&1
REMOTE
vm_commit="$(vm_ssh 'sudo -n cat /srv/clinic/app/RELEASE' </dev/null 2>/dev/null || true)"
host_commit="$(git -C "$RIG_REPO_ROOT" rev-parse HEAD)"
if [ -z "$vm_commit" ]; then
  result_info "no application checkout found at /srv/clinic/app; the helpers that import the application cannot run"; preflight_ok=0
elif [ "$vm_commit" != "$host_commit" ]; then
  result_info "the VM runs $vm_commit but this checkout is $host_commit: findings below describe the VM's commit, and line numbers quoted from this checkout may differ"
fi

# ship the VM-side helpers (root-owned, world-readable, so the clinic user and postgres can read them)
if ! { vm_ssh 'rm -rf /tmp/f_posix_ship' </dev/null && vm_scp_to "$HELPERS" /tmp/f_posix_ship >/dev/null \
  && vm_ssh "sudo -n rm -rf $VMDIR && sudo -n install -d -m 0755 $VMDIR && sudo -n install -m 0644 /tmp/f_posix_ship/* $VMDIR/ \
     && sudo -n sed -i 's/\r\$//' $VMDIR/* && rm -rf /tmp/f_posix_ship" </dev/null; }; then
  result_info "could not copy the helpers to $VMDIR; every check that needs them is skipped"; preflight_ok=0
fi

HAVE_PY=0
if [ "$preflight_ok" = 1 ]; then
  who="$(py whoami.py 2>&1)"
  printf '%s\n' "$who" | result_block '**clinic-python preflight** (who the wrapper runs as, which settings, which database role)'
  if printf '%s\n' "$who" | grep -q '^user=clinic ' && printf '%s\n' "$who" | grep -q '^db_user=clinic_runtime '; then
    HAVE_PY=1
  else
    result_info "clinic-python did not run as user clinic with the runtime database role; checks 1, 2 (application part) and 4 (live part) are skipped"
  fi
fi

# =============================================================================================
# 1. documents cleanup against real links
# =============================================================================================
check1() {
  if [ "$HAVE_PY" != 1 ]; then result_info "1: not run (the application is not runnable under clinic-python)"; return; fi
  local out rc left_files left_rows
  out="$(py documents_links.py 2>&1)"; rc=$?
  record_helper "**1. documents cleanup against real symlinks and hard links** (\`clinic-python $VMDIR/documents_links.py\`, exit code $rc; scenario directories live in $DOCS_ROOT/.drill-f-*; database rows rolled back)" "$out"
  if [ "$(verdicts_in "$out")" -eq 0 ]; then
    result_info "1: the helper produced no verdict (exit code $rc); see the block above; nothing concluded"
  fi
  left_files="$(vm_ssh "sudo -n find $DOCS_ROOT -name '.drill-f-*' | wc -l" </dev/null)"
  left_rows="$(pg clinic -At <<'SQL'
SELECT (SELECT count(*) FROM clinic_documents_attachment WHERE source_name LIKE 'SYN-DRILL-F-%')
     + (SELECT count(*) FROM clinic_identity_user WHERE username LIKE 'syn-drill-f%');
SQL
)"
  if [ "${left_files:-x}" = 0 ] && [ "${left_rows:-x}" = 0 ]; then
    result_pass "1 independent clean-up check: no .drill-f-* path under $DOCS_ROOT and no SYN-DRILL-F row in the database"
  else
    result_fail "1 independent clean-up check: leftovers (paths=${left_files:-?}, rows=${left_rows:-?}); remove with: sudo find $DOCS_ROOT -name '.drill-f-*' -exec chmod -R u+rwX {} + ; sudo rm -rf $DOCS_ROOT/.drill-f-*"
  fi
}

# =============================================================================================
# 2. permissions
# =============================================================================================
check2() {
  local out pout pf shard created fmode smode u r tt
  out="$({ printf 'DOCS=%q\n' "$DOCS_ROOT"; cat <<'REMOTE'
set +e
yn() { "$@" >/dev/null 2>&1 && echo yes || echo no; }
echo "== owner:group mode type path =="
stat -c '%U:%G %a %F %n' "$DOCS" /var/lib/clinic /etc/clinic /etc/clinic/web.env /etc/clinic/migrate.env /etc/clinic/secrets.env 2>&1
echo "RESULT:docs_root_stat=$(sudo -n stat -c '%U:%G %a' "$DOCS")"
echo "RESULT:parent_stat=$(stat -c '%U:%G %a' /var/lib/clinic)"
echo "RESULT:web_env_stat=$(stat -c '%U:%G %a' /etc/clinic/web.env)"
echo "RESULT:migrate_env_stat=$(stat -c '%U:%G %a' /etc/clinic/migrate.env)"
echo "== path walk (namei -mo) =="; namei -mo "$DOCS/x" 2>&1 | head -12
echo "== ACLs =="; getfacl -p "$DOCS" /etc/clinic/web.env /etc/clinic/migrate.env 2>&1 | head -30
echo "== accounts =="; id rig; id www-data; id clinic; getent group clinic
echo "== units (umask and users the services run with) =="
systemctl show clinic-web.service clinic-cleanup.service -p Id -p User -p Group -p UMask -p ReadWritePaths -p PrivateTmp 2>&1
echo "== who can use the documents root =="
for u in clinic www-data rig; do
  if [ "$u" = rig ]; then
    r=$(yn test -r "$DOCS"); x=$(yn test -x "$DOCS"); l=$(yn ls -A "$DOCS")
  else
    r=$(yn sudo -n -u "$u" test -r "$DOCS"); x=$(yn sudo -n -u "$u" test -x "$DOCS"); l=$(yn sudo -n -u "$u" ls -A "$DOCS")
  fi
  echo "$u: read=$r traverse=$x list=$l"
  echo "RESULT:root_read_$u=$r"; echo "RESULT:root_traverse_$u=$x"; echo "RESULT:root_list_$u=$l"
done
echo "== who can read the environment files =="
for f in web.env migrate.env secrets.env; do
  for u in clinic www-data rig; do
    if [ "$u" = rig ]; then v=$(yn test -r /etc/clinic/$f); else v=$(yn sudo -n -u "$u" test -r /etc/clinic/$f); fi
    echo "$f readable by $u: $v"; echo "RESULT:env_${f%.env}_read_$u=$v"
  done
done
echo "== everything under the root: type, mode, owner:group, count =="
sudo -n find "$DOCS" -mindepth 1 -printf '%y %m %u:%g\n' 2>&1 | sort | uniq -c
echo "== entries under the root with the world-read bit (not symlinks) =="
sudo -n find "$DOCS" -mindepth 1 ! -type l -perm -o=r -printf '%u:%g %m %y %p\n' 2>&1 | head -40
echo "RESULT:world_readable_files=$(sudo -n find "$DOCS" -mindepth 1 -type f -perm -o=r 2>/dev/null | wc -l)"
echo "RESULT:world_writable_entries=$(sudo -n find "$DOCS" ! -type l -perm -o=w 2>/dev/null | wc -l)"
echo "RESULT:symlinks_under_root=$(sudo -n find "$DOCS" -type l 2>/dev/null | wc -l)"
echo "RESULT:foreign_owner_or_group=$(sudo -n find "$DOCS" \( ! -user clinic -o ! -group clinic \) 2>/dev/null | wc -l)"
echo "RESULT:multi_link_files=$(sudo -n find "$DOCS" -type f -links +1 2>/dev/null | wc -l)"
echo "== /etc/clinic listing =="; ls -la /etc/clinic 2>&1
REMOTE
} | vm_ssh 'bash -s' 2>&1)"
  printf '%s\n' "$out" | result_block '**2. permissions of the documents root, its children and the environment files** (remote script run as rig with sudo; evidence only, verdicts below)'

  [ "$(rv "$out" docs_root_stat)" = "clinic:clinic 750" ] && result_pass "2a documents root is clinic:clinic mode 750 as provisioned" \
    || result_fail "2a documents root is '$(rv "$out" docs_root_stat)', expected 'clinic:clinic 750'"
  if [ "$(rv "$out" root_read_clinic)" = yes ] && [ "$(rv "$out" root_traverse_clinic)" = yes ]; then
    result_pass "2b the clinic user can read and traverse the documents root"
  else result_fail "2b the clinic user cannot use the documents root (read=$(rv "$out" root_read_clinic) traverse=$(rv "$out" root_traverse_clinic))"; fi
  for u in www-data rig; do
    if [ "$(rv "$out" root_read_$u)" = no ] && [ "$(rv "$out" root_traverse_$u)" = no ] && [ "$(rv "$out" root_list_$u)" = no ]; then
      result_pass "2c $u cannot read, traverse or list the documents root (its parent /var/lib/clinic is '$(rv "$out" parent_stat)', which blocks the walk too)"
    else result_fail "2c $u can use the documents root (read=$(rv "$out" root_read_$u) traverse=$(rv "$out" root_traverse_$u) list=$(rv "$out" root_list_$u))"; fi
  done
  [ "$(rv "$out" web_env_stat)" = "root:clinic 640" ] && result_pass "2d /etc/clinic/web.env is root:clinic 640" \
    || result_fail "2d /etc/clinic/web.env is '$(rv "$out" web_env_stat)', expected 'root:clinic 640'"
  [ "$(rv "$out" migrate_env_stat)" = "root:root 600" ] && result_pass "2d /etc/clinic/migrate.env is root:root 600" \
    || result_fail "2d /etc/clinic/migrate.env is '$(rv "$out" migrate_env_stat)', expected 'root:root 600'"
  if [ "$(rv "$out" env_migrate_read_clinic)" = no ] && [ "$(rv "$out" env_migrate_read_www-data)" = no ] && [ "$(rv "$out" env_migrate_read_rig)" = no ]; then
    result_pass "2e migrate.env cannot be read by the web user (clinic), nginx (www-data) or rig"
  else result_fail "2e migrate.env is readable (clinic=$(rv "$out" env_migrate_read_clinic) www-data=$(rv "$out" env_migrate_read_www-data) rig=$(rv "$out" env_migrate_read_rig))"; fi
  if [ "$(rv "$out" env_web_read_clinic)" = yes ] && [ "$(rv "$out" env_web_read_www-data)" = no ] && [ "$(rv "$out" env_web_read_rig)" = no ]; then
    result_pass "2e web.env is readable by clinic only (not www-data, not rig)"
  else result_fail "2e web.env readability (clinic=$(rv "$out" env_web_read_clinic) www-data=$(rv "$out" env_web_read_www-data) rig=$(rv "$out" env_web_read_rig))"; fi
  if [ "$(rv "$out" env_secrets_read_clinic)" = no ] && [ "$(rv "$out" env_secrets_read_www-data)" = no ]; then
    result_pass "2e secrets.env is not readable by clinic or www-data"
  else result_fail "2e secrets.env is readable by the web user or nginx"; fi
  if [ "$(rv "$out" world_writable_entries)" = 0 ] && [ "$(rv "$out" symlinks_under_root)" = 0 ] && [ "$(rv "$out" foreign_owner_or_group)" = 0 ]; then
    result_pass "2f nothing under the root is world-writable, a symlink, or owned by anyone but clinic:clinic"
  else result_fail "2f under the root: world-writable=$(rv "$out" world_writable_entries) symlinks=$(rv "$out" symlinks_under_root) foreign owner/group=$(rv "$out" foreign_owner_or_group)"; fi
  if [ "$(rv "$out" world_readable_files)" = 0 ]; then result_pass "2g no file already under the root has the world-read bit"
  else result_fail "2g $(rv "$out" world_readable_files) file(s) already under the root carry the world-read bit (listed in the block)"; fi
  result_info "2h hard-linked files under the root (st_nlink>1) found: $(rv "$out" multi_link_files)"

  # What the application itself creates: one real stage_upload, observed from other users, then removed.
  if [ "$HAVE_PY" != 1 ]; then result_info "2i application-created file mode not observed (the application is not runnable under clinic-python)"; return; fi
  pout="$(py perm_probe.py 2>&1)"
  printf '%s\n' "$pout" | result_block "**2. what the application creates** (\`clinic-python $VMDIR/perm_probe.py\`: one real stage_upload in the real root, row rolled back, file left in place until the next block)"
  pv() { printf '%s
' "$1" | sed -n "s/^$2=//p" | head -1; } # PROBE_KEY=value lines (no RESULT: prefix)
  pf="$(pv "$pout" PROBE_FILE)"; shard="$(pv "$pout" PROBE_SHARD)"; created="$(pv "$pout" PROBE_SHARD_CREATED)"
  fmode="$(pv "$pout" PROBE_FILE_MODE)"; smode="$(pv "$pout" PROBE_SHARD_MODE)"
  if [ -z "$pf" ]; then result_info "2i the probe produced no file path; application-created modes not observed"; return; fi
  tt="$({ printf 'PF=%q\n' "$pf"; cat <<'REMOTE'
set +e
for u in clinic www-data rig; do
  if [ "$u" = rig ]; then v=$(test -r "$PF" 2>/dev/null && echo yes || echo no); else v=$(sudo -n -u "$u" test -r "$PF" 2>/dev/null && echo yes || echo no); fi
  echo "$u can read the app-created file: $v"; echo "RESULT:probe_read_$u=$v"
done
stat -c '%U:%G %a %n' "$PF" "$(dirname "$PF")"
REMOTE
} | vm_ssh 'bash -s' 2>&1)"
  vm_ssh "sudo -n -u clinic rm -f -- '$pf'; if [ '$created' = 1 ]; then sudo -n -u clinic rmdir -- '$shard' 2>/dev/null; fi; true" </dev/null
  printf '%s\n' "$tt" | result_block '**2. can other users open the app-created file?** (the probe file and any shard directory it created were then removed as clinic)'
  result_info "2i the application created the file with mode $fmode and its shard directory with mode $smode (umask of the clinic-python process is in the block; the file is chmod-ed 0444 by services.stage_upload regardless of umask)"
  if [ -n "$fmode" ] && [ $(( 8#$fmode & 8#007 )) -eq 0 ]; then
    result_pass "2j app-created files have no world bits (mode $fmode)"
  else
    result_fail "2j app-created files have the world-read bit (mode $fmode, set by chmod(0o444) in services.stage_upload), not 0640 or stricter; the 0750 root directory is the only barrier"
  fi
  if [ "$(rv "$tt" probe_read_clinic)" = yes ] && [ "$(rv "$tt" probe_read_www-data)" = no ] && [ "$(rv "$tt" probe_read_rig)" = no ]; then
    result_pass "2k despite the file's own mode, only clinic can read an app-created file; www-data and rig are stopped by the 0750 root"
  else result_fail "2k app-created file readability (clinic=$(rv "$tt" probe_read_clinic) www-data=$(rv "$tt" probe_read_www-data) rig=$(rv "$tt" probe_read_rig))"; fi
  if [ -n "$smode" ] && [ $(( 8#$smode & 8#005 )) -ne 0 ]; then
    result_info "2l shard directories are created with mode $smode by mkdir(parents=True) (umask decides); other users still cannot reach them through the 0750 root"
  fi
}

# =============================================================================================
# 3. G02-19 TEMPORARY revoke as a non-owner
# =============================================================================================
SCRATCH_PW=""
scratch_drop() { # drop the scratch database and roles (idempotent)
  [ -n "$SCRATCH_PW" ] || return 0
  pg postgres -At >/dev/null 2>&1 <<SQL
DROP DATABASE IF EXISTS $SCR;
DROP ROLE IF EXISTS $MIG;
DROP ROLE IF EXISTS $RT;
DROP ROLE IF EXISTS $GRP;
SQL
}
scratch_make() { # owner of the scratch database; extra setup SQL on stdin (run in the postgres database after creation)
  local owner="$1" extra; extra="$(cat)"
  pg postgres -At 2>&1 <<SQL
DROP DATABASE IF EXISTS $SCR;
DROP ROLE IF EXISTS $MIG; DROP ROLE IF EXISTS $RT; DROP ROLE IF EXISTS $GRP;
CREATE ROLE $GRP NOLOGIN;
CREATE ROLE $RT LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '$SCRATCH_PW';
CREATE ROLE $MIG LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '$SCRATCH_PW';
CREATE DATABASE $SCR OWNER $owner TEMPLATE template0 ENCODING 'UTF8';
$extra
SQL
}
scratch_scenario() { # tag, description, owner, expectation word (raised|ok), then setup SQL on stdin
  local tag="$1" desc="$2" owner="$3" expect="$4" setup made before helper after temp
  setup="$(cat)"
  made="$(printf '%s\n' "$setup" | scratch_make "$owner")"
  before="$(pg postgres -At <<SQL 2>&1
SELECT 'RESULT:db_owner=' || pg_get_userbyid(datdba) FROM pg_database WHERE datname = '$SCR';
SELECT 'RESULT:runtime_has_temporary_before=' || has_database_privilege('$RT', '$SCR', 'TEMPORARY');
SELECT 'RESULT:migrator_owns=' || (pg_get_userbyid(datdba) = '$MIG') FROM pg_database WHERE datname = '$SCR';
SQL
)"
  helper="$(py temporary_revoke.py "$SCR" "$MIG" "$RT" "$SCRATCH_PW" 2>&1)"
  after="$(pg postgres -At <<SQL 2>&1
SELECT 'RESULT:runtime_has_temporary_after=' || has_database_privilege('$RT', '$SCR', 'TEMPORARY');
SELECT 'RESULT:public_has_temporary_after=' || EXISTS (SELECT 1 FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) x
       WHERE d.datname = '$SCR' AND x.grantee = 0 AND x.privilege_type = 'TEMPORARY');
SQL
)"
  temp="$(as_scratch "$RT" <<'SQL'
SELECT 'RESULT:acting_as=' || current_user || ' session_user=' || session_user;
CREATE TEMP TABLE drill_f_t (x int);
SQL
)"
  { echo "# $desc"; echo "# scratch database $SCR, owner $owner, migrator role $MIG, runtime role $RT"
    echo "## setup (superuser; any output here is a warning or error)"; echo "$made"; echo "## before"; echo "$before"
    echo "## the real operations 0002 restrict() run as $MIG"; echo "$helper"; echo "## after"; echo "$after"
    echo "## CREATE TEMP TABLE as the runtime role"; echo "$temp"; } | result_block "**$tag**"
  S_OUTCOME="$(rv "$helper" outcome)"; S_EXC="$(rv "$helper" exception)"
  S_AFTER="$(rv "$after" runtime_has_temporary_after)"; S_TEMP="$temp"; S_HELPER="$helper"
  if [ -z "$S_OUTCOME" ]; then result_info "$tag: the helper gave no outcome (could not connect as the scratch migrator?): $(printf '%s' "$helper" | tail -1 | cut -c1-200)"; return 1; fi
  if [ "$S_OUTCOME" != "$expect" ]; then result_info "$tag: the outcome was '$S_OUTCOME', not the expected '$expect'"; fi
  return 0
}

check3() {
  if [ "$HAVE_PY" != 1 ]; then result_info "3: not run (the application is not runnable under clinic-python; the real restrict() cannot be imported)"; return; fi
  SCRATCH_PW="$(openssl rand -hex 12 2>/dev/null || printf '%s' "$(date +%s%N)$$" | sha256sum | cut -c1-24)"
  trap scratch_drop EXIT
  local out real

  # S1: non-owner, PostgreSQL's default ACL (PUBLIC holds TEMPORARY)
  if scratch_scenario "3a non-owner migrator, default database ACL" "database owned by postgres; PUBLIC keeps its default CONNECT and TEMPORARY; the migrator is NOT the owner" postgres raised <<<""; then
    if [ "$S_OUTCOME" = raised ] && [ "$S_AFTER" = true ]; then
      result_pass "3a G02-19: as a non-owner the REVOKE changed nothing (server WARNING in the block) and operations 0002's verification raised, so the migration FAILS CLOSED: ${S_EXC:0:160}"
    elif [ "$S_OUTCOME" = ok ]; then
      result_fail "3a G02-19: the migration PASSED silently for a non-owner (runtime still has TEMPORARY after=$S_AFTER)"
    else result_fail "3a G02-19: unexpected outcome=$S_OUTCOME after=$S_AFTER"; fi
  fi

  # S2: production-like ACL (roles script: REVOKE ALL FROM PUBLIC; GRANT CONNECT, TEMPORARY to runtime), owner is NOT the migrator
  if scratch_scenario "3b non-owner migrator, production-like ACL" "database owned by postgres; ALL revoked from PUBLIC; runtime holds CONNECT, TEMPORARY directly (as docker/postgres/init/10-clinic-roles.sh does); migrator holds only CONNECT" postgres raised <<SQL
REVOKE ALL ON DATABASE $SCR FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE $SCR TO $RT;
GRANT CONNECT ON DATABASE $SCR TO $MIG;
SQL
  then
    if [ "$S_OUTCOME" = raised ] && [ "$S_AFTER" = true ]; then
      result_pass "3b G02-19: with the production-like ACL and a non-owner migrator the migration FAILS CLOSED (revoke could not take the direct grant away): ${S_EXC:0:160}"
    elif [ "$S_OUTCOME" = ok ]; then result_fail "3b G02-19: the migration PASSED silently for a non-owner with the production-like ACL"
    else result_fail "3b G02-19: unexpected outcome=$S_OUTCOME after=$S_AFTER"; fi
  fi

  # S3: the intended layout: the migrator owns the database
  if scratch_scenario "3c owner migrator, production-like ACL" "database OWNED by the migrator (the intended layout); ALL revoked from PUBLIC; runtime holds CONNECT, TEMPORARY directly" "$MIG" ok <<SQL
REVOKE ALL ON DATABASE $SCR FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE $SCR TO $RT;
SQL
  then
    if [ "$S_OUTCOME" = ok ] && [ "$S_AFTER" = false ] && printf '%s' "$S_TEMP" | grep -q 'permission denied'; then
      result_pass "3c the owner path works: the revoke took effect, the verification passed, and the runtime role cannot CREATE TEMP TABLE (permission denied)"
    else result_fail "3c owner path: outcome=$S_OUTCOME runtime_has_temporary_after=$S_AFTER temp_table_denied=$(printf '%s' "$S_TEMP" | grep -c 'permission denied')"; fi
  fi

  # S4: blind spot of the verification: a TEMPORARY privilege the runtime role could reach by SET ROLE
  if scratch_scenario "3d owner migrator, TEMPORARY reachable through a NOINHERIT membership" "owner is the migrator, but the runtime role is a member of a group role (SET allowed, INHERIT false) that holds TEMPORARY directly" "$MIG" ok <<SQL
REVOKE ALL ON DATABASE $SCR FROM PUBLIC;
GRANT CONNECT ON DATABASE $SCR TO $RT;
GRANT TEMPORARY ON DATABASE $SCR TO $GRP;
GRANT $GRP TO $RT WITH INHERIT FALSE, SET TRUE;
SQL
  then
    reach="$(as_scratch "$RT" <<SQL
SELECT 'RESULT:logged_in_as=' || session_user;
SET ROLE $GRP;
SELECT 'RESULT:acting_as=' || current_user;
CREATE TEMP TABLE drill_f_t2 (x int);
SELECT 'RESULT:temp_table_created_through_set_role=true';
SQL
)"
    printf '%s\n' "$reach" | result_block '**3d** logged in as the scratch runtime role: SET ROLE to the group role, then CREATE TEMP TABLE'
    if [ "$S_OUTCOME" = ok ] && [ "$(rv "$reach" temp_table_created_through_set_role)" = true ]; then
      result_info "3d BLIND SPOT: operations 0002's verification passed (has_database_privilege on the runtime role is false because it does not inherit) yet the runtime role CAN create temporary tables via SET ROLE; the audit in check 4 flags any clinic-role membership, and the production roles have none"
    else
      result_info "3d no blind spot observed (outcome=$S_OUTCOME, temp via SET ROLE=$(rv "$reach" temp_table_created_through_set_role))"
    fi
  fi

  scratch_drop
  out="$(pg postgres -At <<SQL 2>&1
SELECT 'RESULT:scratch_databases_left=' || count(*) FROM pg_database WHERE datname = '$SCR';
SELECT 'RESULT:scratch_roles_left=' || count(*) FROM pg_roles WHERE rolname IN ('$MIG', '$RT', '$GRP');
SQL
)"
  if [ "$(rv "$out" scratch_databases_left)" = 0 ] && [ "$(rv "$out" scratch_roles_left)" = 0 ]; then
    result_pass "3e scratch database and roles dropped"
  else result_fail "3e scratch objects left behind: $out; drop with: sudo -u postgres psql -c 'DROP DATABASE $SCR' -c 'DROP ROLE $MIG, $RT, $GRP'"; fi
  trap - EXIT

  # The real database
  real="$(pg clinic -At <<'SQL' 2>&1
SELECT 'RESULT:db_owner=' || pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'clinic';
SELECT 'RESULT:runtime_has_temporary=' || has_database_privilege('clinic_runtime', 'clinic', 'TEMPORARY');
SELECT 'RESULT:migrator_has_temporary=' || has_database_privilege('clinic_migrator', 'clinic', 'TEMPORARY');
SELECT 'RESULT:public_temporary_in_acl=' || EXISTS (SELECT 1 FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) x
       WHERE d.datname = 'clinic' AND x.grantee = 0 AND x.privilege_type = 'TEMPORARY');
SELECT 'datacl: ' || coalesce(datacl::text, '(null: built-in default)') FROM pg_database WHERE datname = 'clinic';
SELECT 'applied: ' || app || '.' || name FROM django_migrations WHERE app = 'clinic_operations' AND name LIKE '0002%';
SQL
)"
  real="$real"$'\n'"$(as_runtime <<'SQL'
SELECT 'RESULT:acting_as=' || current_user || ' session_user=' || session_user;
CREATE TEMP TABLE drill_f_tmp (x int);
SQL
)"
  printf '%s\n' "$real" | result_block '**3f the real clinic database** (the facts as postgres; the last lines from a REAL login as clinic_runtime using the password from web.env, which is never printed)'
  if [ "$(rv "$real" db_owner)" = clinic_migrator ]; then result_pass "3f the real database is owned by clinic_migrator, so operations 0002's revoke ran on the owner path"
  else result_fail "3f the real database owner is '$(rv "$real" db_owner)', not clinic_migrator: a migration run now would fail closed or be skipped"; fi
  if [ "$(rv "$real" runtime_has_temporary)" = false ] && [ "$(rv "$real" public_temporary_in_acl)" = false ]; then
    result_pass "3f has_database_privilege('clinic_runtime','clinic','TEMPORARY') is false and PUBLIC does not hold TEMPORARY"
  else result_fail "3f the runtime role can create temporary tables (runtime=$(rv "$real" runtime_has_temporary) public_in_acl=$(rv "$real" public_temporary_in_acl))"; fi
  if printf '%s' "$real" | grep -q 'permission denied to create temporary tables'; then
    result_pass "3f CREATE TEMP TABLE as clinic_runtime is refused: permission denied to create temporary tables"
  else result_fail "3f CREATE TEMP TABLE as clinic_runtime was not refused (see the block)"; fi
  result_info "3g migrator TEMPORARY in the real database (owner privileges, expected true): $(rv "$real" migrator_has_temporary)"
}

# =============================================================================================
# 4. privilege audit + G02-21 live
# =============================================================================================
check4() {
  local out n
  audit "4a" audit_roles.sql "role attributes, memberships, per-role settings (clinic_migrator, clinic_runtime)"
  if [ "$(rv "$AUDIT_OUT" application_roles_present)" != 2 ]; then result_fail "4a both application roles must exist (found '$(rv "$AUDIT_OUT" application_roles_present)')"; fi
  audit "4b" audit_database.sql "database owner and ACL, schema owners and ACLs, what the runtime role may create"
  audit "4c" audit_default_acl.sql "default privileges (pg_default_acl)"
  for key in function_default_without_public_execute table_default_runtime_sIUD sequence_default_runtime_usage_select; do
    if [ "$(rv "$AUDIT_OUT" "$key")" = true ]; then result_pass "4c default privilege present FOR ROLE clinic_migrator: $key"
    else result_fail "4c default privilege missing or wrong: $key = '$(rv "$AUDIT_OUT" "$key")' (operations 0002 should have stated it)"; fi
  done
  audit "4d" audit_relations.sql "every table and view: owner, the runtime role's effective privileges, PUBLIC grants, guard triggers"
  audit "4e" audit_functions.sql "every sequence, function and type: owner, PUBLIC EXECUTE, SECURITY DEFINER, search_path, runtime EXECUTE"

  out="$(pg clinic 2>&1 <<'SQL'
\echo -- test 1: call a guard function directly as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; SELECT clinic_refuse_change(); ROLLBACK;
\echo -- test 2: CREATE TABLE in public as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; CREATE TABLE public.drill_f_x (x int); ROLLBACK;
\echo -- test 3: CREATE SCHEMA as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; CREATE SCHEMA drill_f_s; ROLLBACK;
\echo -- test 4: TRUNCATE an audit table as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; TRUNCATE clinic_operations_auditevent; ROLLBACK;
\echo -- test 5: DELETE from an append-only table as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; DELETE FROM clinic_operations_auditevent; ROLLBACK;
\echo -- test 6: switch the guard triggers off as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; ALTER TABLE clinic_operations_posteddocument DISABLE TRIGGER ALL; ROLLBACK;
\echo -- test 7: write the migration history as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; INSERT INTO django_migrations (app, name, applied) VALUES ('drill_f', '0001', now()); ROLLBACK;
\echo -- test 8: create a function as the runtime role
BEGIN; SET LOCAL ROLE clinic_runtime; CREATE FUNCTION public.drill_f_fn() RETURNS int LANGUAGE sql AS 'select 1'; ROLLBACK;
SQL
)"
  printf '%s\n' "$out" | result_block '**4f negative tests as clinic_runtime** (each in its own BEGIN ... ROLLBACK, run by the superuser after SET LOCAL ROLE; every statement must be refused)'
  n="$(printf '%s\n' "$out" | grep -c 'ERROR:  \(permission denied\|must be owner\)' || true)"
  if [ "$n" -eq 8 ]; then result_pass "4f all 8 negative tests were refused with permission denied / must be owner"
  else result_fail "4f only $n of 8 negative tests were refused; the unrefused ones are the statements with no ERROR line after them in the block"; fi

  if [ "$HAVE_PY" != 1 ]; then result_info "4g G02-21 live demonstration not run (the application is not runnable under clinic-python)"; else
    local live rc
    live="$(py cross_document.py 2>&1)"; rc=$?
    record_helper "**4g G02-21 live demonstration as the runtime role** (\`clinic-python $VMDIR/cross_document.py\`, exit code $rc; one transaction, rolled back)" "$live"
    if [ "$(verdicts_in "$live")" -eq 0 ]; then result_info "4g the live demonstration produced no verdict (exit code $rc); see the block; nothing concluded"; fi
    left="$(pg clinic -At <<'SQL'
SELECT (SELECT count(*) FROM clinic_operations_posteddocument WHERE number LIKE 'SYN-DRILL-F%')
     + (SELECT count(*) FROM clinic_finance_account WHERE code LIKE 'SYN-DRILL-F%')
     + (SELECT count(*) FROM clinic_identity_user WHERE username LIKE 'syn-drill-f%');
SQL
)"
    if [ "${left:-x}" = 0 ]; then result_pass "4g independent check: no SYN-DRILL-F row is left in the database"
    else result_fail "4g independent check: ${left:-?} SYN-DRILL-F row(s) left in the database"; fi
  fi
  result_info "4h stock-movement variant of G02-21 not run live: it needs an item, batch, scope, layer and balance row set. Reading the guards (inventory 0005/0006) shows the movement triggers check the scope, batch item, sequence and the period of the row's document, with no notion of which command opened that document (the 'document' references in 0006 are the period-boundary lookup: $(grep -c 'document' "$RIG_REPO_ROOT/src/clinic/inventory/migrations/0006_review_guards.py") lines)"
}

# =============================================================================================
# 5. G02-20 hashtext collision
# =============================================================================================
check5() {
  local out k1 k2 hold r lockout held
  out="$(pgfile clinic collision_hunt.sql '-A -t' 2>&1)"
  printf '%s\n' "$out" | result_block '**5. brute-force search for equal hashtext values** (`psql -f collision_hunt.sql`: generate_series + hashtext only; nothing written)'
  k1="$(rv "$out" uuid_key_a)"; k2="$(rv "$out" uuid_key_b)"
  if [ -n "$k1" ] && [ -n "$k2" ]; then
    result_info "5a REPRODUCED (G02-20): two distinct idempotency-key-shaped strings share hashtext $(rv "$out" uuid_shared_hashtext): $k1 and $k2. Cost: $(rv "$out" uuid_colliding_pairs) colliding pair(s) among $(rv "$out" uuid_keys_generated) random keys, found in $(rv "$out" uuid_search_ms) ms of SQL on this VM (birthday bound: expected $(rv "$out" expected_pairs_among_400000) pairs; 50% chance after about $(rv "$out" keys_for_50_percent_chance_of_one_collision) keys)"
  else
    result_info "5a no colliding pair found among $(rv "$out" uuid_keys_generated) random UUID keys this run (expected about $(rv "$out" expected_pairs_among_400000)); re-run"
  fi
  if [ -n "$(rv "$out" ref_key_a)" ]; then
    result_info "5b REPRODUCED (G02-20): two distinct reference-key-shaped strings share hashtext $(rv "$out" ref_shared_hashtext): '$(rv "$out" ref_key_a)' and '$(rv "$out" ref_key_b)' ($(rv "$out" ref_colliding_pairs) pair(s) among $(rv "$out" ref_strings_generated) clerk-style references, $(rv "$out" ref_search_ms) ms)"
  else result_info "5b no colliding reference-style pair found among $(rv "$out" ref_strings_generated) strings"; fi
  result_info "5c operating odds: a NEW key collides with one of k keys currently in flight with probability k/2^32: k=1 $(rv "$out" p_new_key_hits_one_inflight_key), k=10 $(rv "$out" p_new_key_hits_any_of_10_inflight), k=100 $(rv "$out" p_new_key_hits_any_of_100_inflight). A false match only makes the later transaction wait (kernel._lock_key) or report 'in progress' (key_in_flight); it cannot make a posting wrong, but it can serialize unrelated work, and hashtext's output is an internal function not guaranteed across major versions. hashtextextended available: $(rv "$out" hashtextextended_available)"

  if [ -n "$k1" ] && [ -n "$k2" ]; then
    # Hold the lock on k1 in one session; try the colliding k2, the identical k1 and an unrelated key from another.
    ( printf '%s\n' 'BEGIN;' "SELECT pg_advisory_xact_lock(2002, hashtext('$k1'));" 'SELECT pg_sleep(9);' 'COMMIT;' \
      | vm_ssh 'cd /tmp && sudo -n -u postgres psql -X -q -At -d clinic' >/dev/null 2>&1 ) &
    hold=$!
    sleep 4
    lockout="$(pg clinic -At 2>&1 <<SQL
SELECT 'RESULT:advisory_locks_held_in_namespace_2002=' || count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 2002 AND granted;
SELECT 'RESULT:colliding_key_lock_acquired=' || pg_try_advisory_xact_lock(2002, hashtext('$k2'));
SELECT 'RESULT:identical_key_lock_acquired=' || pg_try_advisory_xact_lock(2002, hashtext('$k1'));
SELECT 'RESULT:unrelated_key_lock_acquired=' || pg_try_advisory_xact_lock(2002, hashtext(gen_random_uuid()::text));
SQL
)"
    wait "$hold" 2>/dev/null
    printf '# session 1 holds pg_advisory_xact_lock(2002, hashtext(%s)) for 9 s\n# session 2 then tries the same call shape kernel._lock_key uses, with:\n%s\n' "$k1" "$lockout" | result_block '**5d two sessions**: does the lock on one key block a DIFFERENT key with equal hashtext?'
    held="$(rv "$lockout" advisory_locks_held_in_namespace_2002)"
    if [ "${held:-0}" -lt 1 ]; then
      result_info "5d the holding session was not holding its lock when session 2 ran (held=$held): timing, nothing concluded; re-run"
    else
      [ "$(rv "$lockout" colliding_key_lock_acquired)" = false ] \
        && result_info "5d REPRODUCED (G02-20): session 2 could NOT take the lock for the DIFFERENT key $k2 while session 1 held $k1: the 32-bit hash serialized two unrelated keys" \
        || result_info "5d session 2 acquired the lock for the colliding key (acquired=$(rv "$lockout" colliding_key_lock_acquired)): not serialized this time"
      [ "$(rv "$lockout" identical_key_lock_acquired)" = false ] && result_pass "5e control: the identical key is blocked while held (the lock does its job)" \
        || result_fail "5e control: the identical key was not blocked (acquired=$(rv "$lockout" identical_key_lock_acquired))"
      [ "$(rv "$lockout" unrelated_key_lock_acquired)" = true ] && result_pass "5f control: an unrelated key is not blocked" \
        || result_fail "5f control: an unrelated key was blocked (acquired=$(rv "$lockout" unrelated_key_lock_acquired))"
    fi
  fi
  r="$(grep -n 'CLEANUP_LOCK_TIMEOUT' "$RIG_REPO_ROOT/src/clinic/operations/testing.py" | head -3 | tr '\n' ';')"
  result_info "5g committed_db's 15-second lock timeout under a genuinely stuck thread was NOT run: it is a test-only item (operations/testing.py: $r) that needs a stuck-thread pytest run with the development dependencies, which the production-like VM (uv sync --no-dev) does not have"
}

# ---- run ------------------------------------------------------------------------------------
wants 1 && check1
wants 2 && check2
wants 3 && check3
wants 4 && check4
wants 5 && check5

results_end "$PROVED" "$NOT_PROVED"
rc=$?
[ "$rc" -eq 0 ] || exit 1
