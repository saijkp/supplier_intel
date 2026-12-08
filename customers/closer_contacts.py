"""Contact normalization; never match by display name."""
import re
def phone(value):
    value = str(value or '').strip()
    if '@' in value or value.startswith('group:') or re.search(r'[A-Za-z]', value):  # group/chat identifiers must never become a telephone number
        return None
    digits = re.sub(r'[^0-9]', '', value)
    if digits.startswith('00'): digits = digits[2:]
    if digits.startswith('0'): digits = '44' + digits[1:]
    return '+' + digits if 8 <= len(digits) <= 15 and not digits.startswith('0') else None

