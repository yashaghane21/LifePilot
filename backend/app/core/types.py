"""Field types shared by every API schema."""

from decimal import Decimal
from typing import Annotated

from pydantic import PlainSerializer

# Money and other exact decimals: always a fixed-point JSON string ("0.00000000", "1500.00"),
# never a float and never scientific notation (a zero read back from NUMERIC is Decimal('0E-8')).
DecimalStr = Annotated[Decimal, PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json")]
