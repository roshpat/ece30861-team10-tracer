"""Source-line coverage for System project requests on CPython 3.12."""
import dis
import hashlib
import sys
from contextvars import ContextVar
from pathlib import Path
from types import CodeType


MODULES = ('system.py', 'businessdays.py', 'llm.py', 'store.py', 'validation.py')
request_hits = ContextVar('system_request_hits', default=None)


def executable_lines(code):
    lines = {
        instruction.positions.lineno for instruction in dis.get_instructions(code)
        if instruction.positions.lineno
        and instruction.opname not in {'RESUME', 'RETURN_GENERATOR', 'CACHE', 'EXTENDED_ARG'}
    }
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            lines.update(executable_lines(constant))
    return lines


class SystemCoverage:
    def __init__(self):
        root = Path(__file__).parent
        revision = hashlib.sha256(f'{sys.version_info[:2]}:{sys.flags.optimize}'.encode())
        self.files = {}
        for name in MODULES:
            path = root / name
            source = path.read_text(encoding='utf-8')
            revision.update(name.encode() + b'\0' + source.encode() + b'\0')
            self.files[str(path)] = (name, executable_lines(compile(source, str(path), 'exec')))
        self.revision = revision.hexdigest()
        self.total = sum(len(lines) for _, lines in self.files.values())

        monitor = sys.monitoring
        tool_id = next((slot for slot in (3, 4) if monitor.get_tool(slot) is None), None)
        if tool_id is None:
            raise RuntimeError('No monitoring slot available for System coverage')
        monitor.use_tool_id(tool_id, 'Tracer System coverage')

        def monitor_system_code(code, offset):
            if code.co_filename in self.files and not monitor.get_local_events(tool_id, code):
                monitor.set_local_events(tool_id, code, monitor.events.LINE)

        monitor.register_callback(tool_id, monitor.events.PY_START, monitor_system_code)
        monitor.register_callback(tool_id, monitor.events.LINE, self.record_line)
        monitor.set_events(tool_id, monitor.events.PY_START)

    def record_line(self, code, line):
        hits = request_hits.get()
        if hits is not None:
            name, executable = self.files[code.co_filename]
            if line in executable:
                hits.add(f'{name}:{line}')

    def measure(self, hits):
        return {
            'covered': len(hits),
            'total': self.total,
            'basis': (
                'Executable source lines exercised by System project calls since setup; '
                f'tracer: {", ".join(MODULES)}; source revision {self.revision[:12]}'
            ),
        }


coverage = SystemCoverage()
