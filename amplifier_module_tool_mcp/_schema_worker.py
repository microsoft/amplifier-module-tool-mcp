"""Private one-shot validator entry point; no host/module/Core imports.

Executed as a trusted package file by ``python -I``. Input is exact JSON over
stdin, not pickle or code; stdout is a constant status token. The parent owns
size/depth/time bounds and forcibly joins this process on timeout/cancellation.
This process has no reference retriever and never loads remote schema content.
"""

import json
import sys

def main():
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.validators import validator_for
        from referencing import Registry
    except ImportError:
        sys.stdout.buffer.write(b"dependencies_missing")
        return
    try:
        # Parent bounds schema at256KB and instance at1MB (JSON ASCII encoding).
        payload = sys.stdin.buffer.read(1_300_000)
        if len(payload) >= 1_300_000:
            raise ValueError("Oversized validation payload")
        schema, instance = json.loads(payload)
        cls = validator_for(schema, default=None) if "$schema" in schema else Draft202012Validator
        if cls is None:
            raise ValueError("Unsupported schema dialect")
        cls.check_schema(schema)
        error = next(cls(schema, registry=Registry()).iter_errors(instance), None)
        status = b"ok" if error is None else b"invalid"
    except Exception:
        status = b"schema_error"
    sys.stdout.buffer.write(status)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()