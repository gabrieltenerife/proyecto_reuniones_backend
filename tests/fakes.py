"""Supabase en memoria: solo lo que usan las cuentas y el panel de administración."""

from types import SimpleNamespace


class Query:
    def __init__(self, tables, name):
        self.tables, self.name, self.filters = tables, name, []
        self.action, self.values, self.span = None, None, slice(None)

    def select(self, *_):
        return self

    order = select

    def range(self, start, end):
        self.span = slice(start, end + 1)
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def update(self, values):
        self.action, self.values = "update", values
        return self

    def delete(self):
        self.action = "delete"
        return self

    def execute(self):
        assert self.filters or self.action is None, "cambio sin filtro"
        rows = self.tables[self.name]
        found = [r for r in rows if all(r[k] == v for k, v in self.filters)]
        if self.action == "update":
            [row.update(self.values) for row in found]
        if self.action == "delete":
            self.tables[self.name] = [r for r in rows if r not in found]
        return SimpleNamespace(data=[dict(r) for r in found[self.span]])


class Storage:
    def __init__(self, files):
        self.files, self.fail = files, False

    def from_(self, bucket):
        def remove(paths):
            if self.fail:
                raise RuntimeError("almacenamiento caído")
            self.files -= {(bucket, path) for path in paths}

        def listing(folder, _):
            prefix = f"{folder}/"
            return [
                {"name": path[len(prefix) :]}
                for name, path in self.files
                if name == bucket and path.startswith(prefix)
            ]

        return SimpleNamespace(remove=remove, list=listing)
