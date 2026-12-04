import ast
from bisect import bisect_left
from io import StringIO
from itertools import accumulate, pairwise
from tokenize import NAME, OP, generate_tokens
from typing import NamedTuple

PAIRS = (('==', '!='), ('<', '<='), ('>', '>='), ('is', 'is not'), ('in', 'not in'), ('and', 'or'))
SWAPS = dict(PAIRS) | {right: left for left, right in PAIRS}


class Mutation(NamedTuple):
    line: int
    column: int
    operator: str
    start: int
    end: int
    replacement: str

    def apply(self, source):
        return source[: self.start] + self.replacement + source[self.end :]


def _replacement(node, source):
    match node:
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            return node, 'remove_not', f'({ast.get_source_segment(source, operand)})'
        case ast.Constant(value=value) if type(value) is bool:
            return node, 'boolean_literal', str(not value)
        case ast.Constant(value=value) if type(value) is int:
            return node, 'increment_integer', str(value + 1)
        case ast.If(test=test) | ast.While(test=test) | ast.IfExp(test=test) if not isinstance(test, ast.Compare):
            return test, 'negate_condition', f'not ({ast.get_source_segment(source, test)})'
        case ast.Expr(value=ast.Call()):
            return node, 'replace_call_with_pass', 'pass'
        case ast.Raise():
            return node, 'replace_raise_with_pass', 'pass'
        case ast.Return(value=value) if value is not None:
            return node, 'replace_return_with_none', 'return None'


def _edits(node, source, tokens, position):
    if isinstance(node, (ast.Compare, ast.BoolOp)):
        operands = [node.left, *node.comparators] if isinstance(node, ast.Compare) else node.values
        operator = 'comparison' if isinstance(node, ast.Compare) else 'boolean_operator'
        for left, right in pairwise(operands):
            start = bisect_left(tokens, (position(left, end=True),))
            end = bisect_left(tokens, (position(right),))
            between = tokens[start:end]
            yield between[0][0], between[-1][1], operator, SWAPS[' '.join(token[2] for token in between)]
    elif replacement := _replacement(node, source):
        target, operator, value = replacement
        yield position(target), position(target, end=True), operator, value


def generate(source, changed):
    tree = ast.parse(source)
    lines = source.split('\n')
    encoded = [line.encode() for line in lines]
    offsets = list(accumulate((len(line) + 1 for line in lines), initial=0))
    tokens = [
        (token.start, token.end, token.string)
        for token in generate_tokens(StringIO(source).readline)
        if token.type in (NAME, OP) and (token.string in SWAPS or token.string == 'not')
    ]

    def position(node, *, end=False):
        line, column = (node.end_lineno, node.end_col_offset) if end else (node.lineno, node.col_offset)
        return line, len(encoded[line - 1][:column].decode())

    for node in ast.walk(tree):
        for (line, column), (end_line, end_column), operator, value in _edits(node, source, tokens, position):
            if line not in changed:
                continue
            start, end = offsets[line - 1] + column, offsets[end_line - 1] + end_column
            if value == source[start:end]:
                continue
            mutation = Mutation(line, column, operator, start, end, value)
            try:
                compile(mutation.apply(source), '<mutation>', 'exec')
            except SyntaxError:
                continue
            yield mutation
