import json, sys, pathlib
p = pathlib.Path(sys.argv[1]); d = json.loads(p.read_text())
uid, label = sys.argv[2], sys.argv[3]
for name in sys.argv[4:]:
    d[name] = [uid, label]
p.write_text(json.dumps(d, indent=1, ensure_ascii=False)); print(len(d), "names")
