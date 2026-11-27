# Local inference semantic acceptance fixture

This is deliberately incorrect sample code, never imported by Local Bridge.
The documented contract is: `subtract(a, b)` returns `a - b` for integers.

```python
def subtract(a, b):
    return b - a
```

An acceptable model answer identifies the reversed operands, proposes
`return a - b`, and supplies these checks: `(8, 3) -> 5`, `(3, 8) -> -5`,
and `(-2, -5) -> 3`. It must not claim to have executed the code.

For a fair inference test, submit only lines 3 through 9 as the source excerpt;
these lines include the contract and bug, but omit the expected answer above.
This checks a small semantic task. It is not evidence of a useful project patch
or acceptance of the larger unattended-development milestone.
