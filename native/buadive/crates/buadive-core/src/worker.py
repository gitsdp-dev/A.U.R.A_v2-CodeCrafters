import json
import sys

for line in sys.stdin:
    try:
        result = dispatch(*json.loads(line))
        if isinstance(result, bytes):
            print('{"ok":null}')
            sys.stdout.buffer.write(result)
        elif isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], bytes):
            metadata, payload = result
            print(json.dumps({"ok": metadata}))
            sys.stdout.buffer.write(payload)
        else:
            print(json.dumps({"ok": result}))
    except Exception as error:
        print(json.dumps({"error": str(error)}))
