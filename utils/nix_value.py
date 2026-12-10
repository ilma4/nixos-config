"""Read and replace simple, single-line Nix string assignments."""

from dataclasses import dataclass
import re


_ASSIGNMENT = re.compile(r'(\s*)([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*"([^"]*)";(.*)')


@dataclass(frozen=True)
class Assignment:
    index: int
    indent: str
    name: str
    value: str
    trailing: str

    def line_with_value(self, value):
        validate_value(value)
        return f'{self.indent}{self.name} = "{value}";{self.trailing}'


def assignments(lines):
    return [
        Assignment(index, *match.groups())
        for index, line in enumerate(lines) if (match := _ASSIGNMENT.fullmatch(line))
    ]


def select_assignment(name, parsed):
    matches = [assignment for assignment in parsed if assignment.name == name]
    if len(matches) != 1:
        problem = "is not unique" if matches else "was not found"
        raise RuntimeError(f'Error: Version variable "{name}" {problem}')
    return matches[0]


def validate_value(value):
    if not value:
        raise RuntimeError("Error: version must not be empty")
    if re.search(r'["\\\n\r]|\$\{', value):
        raise RuntimeError(
            f"Error: version contains characters this script will not quote safely: {value!r}"
        )
