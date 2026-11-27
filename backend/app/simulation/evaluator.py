"""Concrete interpretation of the existing validated Stage 6 AST, never source code."""

from fractions import Fraction

from app.schemas.formal import Operator as O
from app.schemas.formal import VariableType as T
from app.verification.compiler import exact, scope_key


class MissingValue(ValueError):
    pass


class UnsupportedBehavior(ValueError):
    pass


def key(scope, name):
    return scope_key(scope) + ":" + name


def decode(definition, value, *, allow_unknown=False, bits=4096):
    if value is None:
        if allow_unknown and definition.role == "outcome":
            return None
        raise MissingValue("A required state value is unknown")
    if definition.type == T.boolean:
        if type(value) is not bool:
            raise ValueError("Boolean state requires a Boolean value")
        return value
    if definition.type == T.enumeration:
        if type(value) is not str or value not in definition.domain.values:
            raise ValueError("State enum is outside its declared domain")
        return value
    if definition.type == T.integer:
        if type(value) is not int:
            raise ValueError("Integer state requires an exact integer without coercion")
        number = Fraction(value)
    else:
        number = exact(value)
    bounded(number, bits)
    if definition.domain.minimum is not None and number < exact(definition.domain.minimum):
        raise ValueError("State value is below declared domain")
    if definition.domain.maximum is not None and number > exact(definition.domain.maximum):
        raise ValueError("State value is above declared domain")
    return int(number) if definition.type == T.integer else number


def bounded(value, bits):
    if isinstance(value, (int, Fraction)) and not isinstance(value, bool):
        number = Fraction(value)
        if max(number.numerator.bit_length(), number.denominator.bit_length()) > bits:
            raise ValueError("Exact arithmetic size limit exceeded")
    return value


def encode(value, definition=None):
    if isinstance(value, Fraction):
        if definition is not None and definition.type == T.integer:
            if value.denominator != 1:
                raise ValueError("Fractional transition cannot update an integer")
            return value.numerator
        return f"{value.numerator}/{value.denominator}"
    return value


def compute(expression, values, bits=4096):
    op = expression.op
    if op == O.var:
        if expression.name not in values or values[expression.name] is None:
            raise MissingValue("Expression reads an unknown state variable")
        return values[expression.name]
    if op == O.const:
        if expression.value_type in {T.integer, T.rational}:
            value = exact(expression.value)
            return value.numerator if expression.value_type == T.integer else value
        return expression.value
    # Lazy logic preserves Boolean semantics without inventing unknown values.
    if op == O.and_:
        unknown = False
        for arg in expression.args:
            try:
                if compute(arg, values, bits) is False:
                    return False
            except MissingValue:
                unknown = True
        if unknown:
            raise MissingValue("Logical expression depends on unknown state")
        return True
    if op == O.or_:
        unknown = False
        for arg in expression.args:
            try:
                if compute(arg, values, bits) is True:
                    return True
            except MissingValue:
                unknown = True
        if unknown:
            raise MissingValue("Logical expression depends on unknown state")
        return False
    if op == O.ite:
        return compute(
            expression.args[1 if compute(expression.args[0], values, bits) else 2], values, bits
        )
    if op == O.implies:
        if compute(expression.args[0], values, bits) is False:
            return True
        return compute(expression.args[1], values, bits)
    args = [compute(a, values, bits) for a in expression.args]
    dispatch = {
        O.not_: lambda: not args[0],
        O.eq: lambda: args[0] == args[1],
        O.ne: lambda: args[0] != args[1],
        O.lt: lambda: args[0] < args[1],
        O.le: lambda: args[0] <= args[1],
        O.gt: lambda: args[0] > args[1],
        O.ge: lambda: args[0] >= args[1],
        O.add: lambda: args[0] + args[1],
        O.sub: lambda: args[0] - args[1],
        O.mul: lambda: args[0] * args[1],
        O.div: lambda: Fraction(args[0]) / Fraction(args[1]),
    }
    if op not in dispatch:
        raise UnsupportedBehavior("Operator is outside the validated concrete subset")
    return bounded(dispatch[op](), bits)


def context(state, scope, bits=4096):
    return {
        v.definition.name: decode(v.definition, v.value, allow_unknown=True, bits=bits)
        for v in state.variables.values()
        if v.scope == scope
    }


def auto_assignments(rule):
    """Only functional outcome equalities define automatic transitions; bounds remain checks."""
    definitions = {v.name: v for v in rule.variables}
    expressions = (
        rule.consequence.expression.args
        if rule.consequence.expression.op == O.and_
        else [rule.consequence.expression]
    )
    assignments = []
    from app.schemas.simulations import TransitionAssignment
    from app.verification.compiler import walk

    for expression in expressions:
        if expression.op != O.eq:
            return []
        left, right = expression.args
        if left.op != O.var or definitions[left.name].role != "outcome":
            return []
        if any(n.op == O.var and definitions[n.name].role != "input" for n, _ in walk(right)):
            return []
        assignments.append(TransitionAssignment(variable=left.name, expression=right))
    return assignments
