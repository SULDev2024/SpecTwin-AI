"""Allowlisted, typed linear AST compilation into a private Z3 context."""

import re
from fractions import Fraction

import z3
from app.document_processing.common import stable_id
from app.schemas.formal import FormalUnit
from app.schemas.formal import Operator as O
from app.schemas.formal import VariableType as T

NUMERIC = {T.integer, T.rational}


def exact(value):
    if (
        type(value) not in {str, int}
        or len(str(value)) > 80
        or not re.fullmatch(r"-?\d{1,40}(?:\.\d{1,40}|/\d{1,40})?", str(value))
    ):
        raise ValueError("Expected a bounded exact integer, decimal or rational")
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("Invalid exact number or zero denominator") from exc


def scope_key(scope):
    return stable_id("scope", scope.model_dump(mode="json"))


def walk(expression):
    stack = [(expression, 1)]
    while stack:
        current, depth = stack.pop()
        yield current, depth
        stack.extend((a, depth + 1) for a in current.args)


class Compiler:
    def __init__(self, rules):
        self.context = z3.Context()
        self.variables, self.symbols, self.scopes, self.enums = {}, {}, {}, {}
        for rule in rules:
            scope = scope_key(rule.scope)
            self.scopes[scope] = rule.scope
            names = [v.name for v in rule.variables]
            if len(names) != len(set(names)):
                raise ValueError("Duplicate variable definition in rule")
            for variable in rule.variables:
                self.validate_variable(variable)
                key = (scope, variable.name)
                if key in self.variables:
                    if self.variables[key].model_dump(exclude={"description"}) != (
                        variable.model_dump(exclude={"description"})
                    ):
                        raise ValueError("Incompatible definitions for a shared scoped variable")
                    continue
                self.variables[key] = variable
                name = stable_id("variable", scope, variable.name)
                factory = {
                    T.boolean: z3.Bool,
                    T.integer: z3.Int,
                    T.rational: z3.Real,
                    T.enumeration: z3.String,
                }[variable.type]
                self.symbols[key] = factory(name, ctx=self.context)
                if variable.type == T.enumeration:
                    enum = variable.unit.enumeration
                    values = tuple(sorted(variable.domain.values))
                    if enum in self.enums and self.enums[enum] != values:
                        raise ValueError("Inconsistent enumeration definitions")
                    self.enums[enum] = values

    @staticmethod
    def validate_variable(variable):
        type, unit, domain = variable.type, variable.unit, variable.domain
        if type == T.boolean and unit != FormalUnit():
            raise ValueError("Boolean variables must be dimensionless")
        if unit.kind in {"money_major", "seconds"} and type not in NUMERIC:
            raise ValueError("Monetary/time quantities require numeric variables")
        if type == T.enumeration:
            if not unit.enumeration or not domain.values or domain.minimum or domain.maximum:
                raise ValueError("Enumeration requires named finite domain")
            if len(domain.values) != len(set(domain.values)) or any(
                not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v) for v in domain.values
            ):
                raise ValueError("Invalid enumeration members")
        elif domain.values or unit.enumeration or unit.kind == "period":
            raise ValueError("Only enums can use enumerated or period domains")
        if type not in NUMERIC and (domain.minimum is not None or domain.maximum is not None):
            raise ValueError("Numeric domains require numeric variables")
        if unit.kind in {"count", "money_minor"} and type != T.integer:
            raise ValueError("Counts and minor currency amounts require integer variables")
        for bound in (domain.minimum, domain.maximum):
            if bound is not None and exact(bound).denominator != 1 and type == T.integer:
                raise ValueError("Integer domain requires integer bounds")

    def literal(self, expression):
        type, value, unit = expression.value_type, expression.value, expression.unit or FormalUnit()
        if type == T.boolean:
            if type_of(value) is not bool or unit != FormalUnit():
                raise ValueError("Invalid Boolean literal")
            result = z3.BoolVal(value, ctx=self.context)
        elif type in NUMERIC:
            number = exact(value)
            if type == T.integer and number.denominator != 1:
                raise ValueError("Integer literal cannot have fractional part")
            if unit.enumeration or unit.kind == "period":
                raise ValueError("Numeric literal cannot have enumeration unit")
            if unit.kind in {"count", "money_minor"} and type != T.integer:
                raise ValueError("Count/minor-currency literals must be integers")
            result = (
                z3.IntVal(number.numerator, ctx=self.context)
                if type == T.integer
                else z3.RealVal(f"{number.numerator}/{number.denominator}", ctx=self.context)
            )
        else:
            if type_of(value) is not str or value not in self.enums.get(unit.enumeration, ()):
                raise ValueError("Unknown enumeration literal")
            result = z3.StringVal(value, ctx=self.context)
        return result, type, unit

    def compile(self, expression, scope, allowed_names=None):
        if expression.op == O.var:
            key = (scope, expression.name)
            if key not in self.symbols or (
                allowed_names is not None and expression.name not in allowed_names
            ):
                raise ValueError("Undefined or undeclared scoped variable")
            variable = self.variables[key]
            return self.symbols[key], variable.type, variable.unit
        if expression.op == O.const:
            return self.literal(expression)
        compiled = [self.compile(a, scope, allowed_names) for a in expression.args]
        values, types, units = zip(*compiled)
        op = expression.op
        if op in {O.and_, O.or_, O.not_, O.implies}:
            if any(t != T.boolean for t in types):
                raise ValueError("Logical operands must be Boolean")
            result = {
                O.and_: lambda: z3.And(*values),
                O.or_: lambda: z3.Or(*values),
                O.not_: lambda: z3.Not(values[0]),
                O.implies: lambda: z3.Implies(*values),
            }[op]()
            return result, T.boolean, FormalUnit()
        if op == O.ite:
            if types[0] != T.boolean or units[1] != units[2] or not compatible(types[1:]):
                raise ValueError("Invalid conditional expression types/units")
            return z3.If(*values), numeric_type(types[1:]), units[1]
        if op in {O.eq, O.ne, O.lt, O.le, O.gt, O.ge, O.add, O.sub}:
            if units[0] != units[1] or not compatible(types):
                raise ValueError("Incompatible operand types, units, currency or time basis")
            if op not in {O.eq, O.ne} and any(t not in NUMERIC for t in types):
                raise ValueError("Ordered/arithmetic operands must be numeric")
            result = {
                O.eq: lambda: values[0] == values[1],
                O.ne: lambda: values[0] != values[1],
                O.lt: lambda: values[0] < values[1],
                O.le: lambda: values[0] <= values[1],
                O.gt: lambda: values[0] > values[1],
                O.ge: lambda: values[0] >= values[1],
                O.add: lambda: values[0] + values[1],
                O.sub: lambda: values[0] - values[1],
            }[op]()
            return (
                result,
                (numeric_type(types) if op in {O.add, O.sub} else T.boolean),
                (units[0] if op in {O.add, O.sub} else FormalUnit()),
            )
        if op in {O.mul, O.div}:
            if any(t not in NUMERIC for t in types):
                raise ValueError("Arithmetic operands must be numeric")
            constant = (
                1
                if op == O.div
                else next(
                    (
                        i
                        for i, a in enumerate(expression.args)
                        if a.op == O.const and units[i] == FormalUnit()
                    ),
                    -1,
                )
            )
            if (
                constant == -1
                or expression.args[constant].op != O.const
                or (units[constant] != FormalUnit())
            ):
                raise ValueError("Only dimensionless constant scaling/division is supported")
            if op == O.div:
                if exact(expression.args[1].value) == 0:
                    raise ValueError("Division by zero")
                numerator = z3.ToReal(values[0]) if types[0] == T.integer else values[0]
                denominator = z3.ToReal(values[1]) if types[1] == T.integer else values[1]
                return numerator / denominator, T.rational, units[0]
            return values[0] * values[1], numeric_type(types), units[1 - constant]
        raise ValueError("Unsupported expression operator")

    def boolean(self, expression, scope, allowed_names=None):
        result, type, _ = self.compile(expression, scope, allowed_names)
        if type != T.boolean:
            raise ValueError("Constraint/condition must be Boolean")
        return result

    def domains(self):
        result = {}
        for (scope, name), variable in self.variables.items():
            symbol = self.symbols[(scope, name)]
            domain = variable.domain
            if variable.type == T.enumeration:
                result[f"domain:{scope}:{name}:enum"] = z3.Or(
                    *[symbol == z3.StringVal(v, ctx=self.context) for v in domain.values]
                )
            for label, bound in (("min", domain.minimum), ("max", domain.maximum)):
                if bound is not None:
                    number = exact(bound)
                    value = z3.RealVal(f"{number.numerator}/{number.denominator}", ctx=self.context)
                    result[f"domain:{scope}:{name}:{label}"] = (
                        symbol >= value if label == "min" else symbol <= value
                    )
        return result


def compatible(types):
    return len(set(types)) == 1 or all(t in NUMERIC for t in types)


def numeric_type(types):
    return T.rational if T.rational in types else types[0]


def type_of(value):
    return type(value)
