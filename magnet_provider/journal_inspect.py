"""Offline inspection of retained terminal obligations under exclusive ownership."""
import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
from .terminal_outbox import TerminalOutbox, TerminalOutboxError
from .inspection_document import validate_inspection_document


def inspect_journal(directory: Path):
    store = TerminalOutbox(directory, read_only=True)
    try:
        document = {'schema_id': 'magnet.journal_inspection.v1',
            'recorded_owner': store.recorded_owner(), 'current_automation': 'stopped',
            'inventory_scope': 'retained_terminal_obligations', 'next_actor': 'provider_operator',
            'next_action': 'Preserve retained work. Restore service access before restarting the owning deployment; held commands require investigation of their recorded constraint and must not be blindly replayed.',
            'observed_at': datetime.now(UTC).isoformat(),
            'records': [store.inspection_facts(key) for key, _, _ in store.records()]}
        return validate_inspection_document(document)
    finally:
        store.close()


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(arguments)
    try:
        print(json.dumps(inspect_journal(Path('/var/lib/magnet-provider/terminal')), sort_keys=True))
    except (TerminalOutboxError, OSError, ValueError, TypeError) as error:
        parser.exit(2, f'Cannot inspect retained terminal work: {error}. Preserve the outbox and restore its owning deployment before recovery.\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
