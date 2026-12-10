"""Preflight for drill (f): who am I under clinic-python, and does the application import?"""

import os
import pwd
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _drill

_drill.bootstrap_django()
from django.conf import settings  # noqa: E402

database = settings.DATABASES["default"]
print(f"user={pwd.getpwuid(os.geteuid()).pw_name} uid={os.geteuid()} gid={os.getegid()}")
print(f"settings={os.environ.get('DJANGO_SETTINGS_MODULE')} python={sys.version.split()[0]}")
print(
    f"db_user={database.get('USER')} db_name={database.get('NAME')} "
    f"db_host={database.get('HOST')} db_port={database.get('PORT')}"
)
print(f"documents_root={getattr(settings, 'CLINIC_DOCUMENTS_ROOT', None)}")
print(f"base_dir={settings.BASE_DIR}")
