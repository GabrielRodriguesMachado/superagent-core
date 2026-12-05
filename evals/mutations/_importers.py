import ast


def _imported(path):
    names = set()
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.update((node.module, *(f'{node.module}.{alias.name}' for alias in node.names)))
    return names


def importers(root, changed, files):
    modules = {file: file[:-3].replace('/', '.').removesuffix('.__init__') for file in files}
    tests = {file: list(changed) for file in files}
    for path in sorted((root / 'tests').rglob('test_*.py')):
        name, names = path.relative_to(root).as_posix(), _imported(path)
        for file, module in modules.items():
            if module in names and name not in changed:
                tests[file].append(name)
    return tests
