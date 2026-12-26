"""Use the same NAS file transport as the packaged client scripts."""
import importlib.util
import sys
from loop_anything.paths import platform_skill_directory

path = platform_skill_directory() / 'scripts/team_transport.py'
spec = importlib.util.spec_from_file_location('_loop_anything_team_transport', path)
core = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, core)
spec.loader.exec_module(core)
connect = core.connect
Nas = core.Nas
address = core.address
atomic_json = core.atomic_json
publish_message = core.publish_message
read_message = core.read_message
