#!/usr/bin/env python3
"""Generate the vertical stack of Mushroom cards for the recent operations.

Lovelace has no loop, so the repeated blocks are generated. Edit BLOCK once and
run it again to get the whole card.

    python3 gen_mushroom_card.py [BLOCKS] [ENTITY_ID] [TITLE] [--section] > card.yaml

Defaults: 10 blocks, auto, "Recent operations". Paste the
result in the card's code editor.
"""
import sys
import textwrap

# --section: wrap the card in a dashboard section (type: grid)
SECTION = "--section" in sys.argv
if SECTION:
    sys.argv.remove("--section")

BLOCKS = int(sys.argv[1]) if len(sys.argv) > 1 else 10
# "auto" (default): the card looks the sensor up itself. Give an entity id only if
# you have more than one Remootio.
ENTITY = sys.argv[2] if len(sys.argv) > 2 else "auto"
TITLE = sys.argv[3] if len(sys.argv) > 3 else "Recent operations"

if ENTITY == "auto":
    # The sensor of the integration that has the "operations" attribute.
    LIST = ("{% set s = expand(integration_entities('remootio'))"
            " | selectattr('attributes.operations', 'defined') | list | first %}")
    OPERATIONS = "(s.attributes.operations if s else [])"
else:
    LIST = ""
    OPERATIONS = f"(state_attr('{ENTITY}', 'operations') or [])"

OP = LIST + "{% set op = " + OPERATIONS + "[@I@] | default({}, true) %}"

BLOCK = """\
  # --- OPERATION @N@ ---
  - type: custom:mushroom-template-card
    layout: horizontal
    primary: >
      @OP@
      {{ op.text }}
    secondary: >
      @OP@
      {% set dt = (as_datetime(op.at) | as_local) if op.at else none %}
      {{ [op.when_text or (dt.strftime('%d/%m %H:%M') if dt else ''), op.via_text, op.key_type_text] | select | join(' · ') }}
    icon: >
      @OP@
      {% set via = (op.via or '') | lower %}
      {{ 'mdi:garage-open' if op.event_type == 'opened_without_key' else ('mdi:garage-alert' if op.event_type == 'left_open' else ('mdi:gesture-tap-button' if op.event_type == 'manual_button' else ('mdi:bluetooth' if via == 'bluetooth' else ('mdi:wifi' if via == 'wifi' else ('mdi:web' if via == 'internet' else 'mdi:key'))))) }}
    icon_color: >
      @OP@
      {% set kt = (op.key_type or '') | lower %}
      {{ 'orange' if op.event_type in ['opened_without_key', 'manual_button'] else ('red' if op.event_type == 'left_open' else ('green' if 'master' in kt else ('amber' if 'guest' in kt else ('purple' if 'api' in kt else 'blue')))) }}
    visibility:
      - condition: template
        value_template: >
          @LIST@{{ @OPERATIONS@ | count > @I@ }}
"""

out = [f"type: vertical-stack\ntitle: {TITLE}\ncards:\n"]
for i in range(BLOCKS):
    out.append(
        BLOCK.replace("@OP@", OP)
        .replace("@LIST@", LIST)
        .replace("@OPERATIONS@", OPERATIONS)
        .replace("@I@", str(i))
        .replace("@N@", str(i + 1))
    )

card = "".join(out)
if SECTION:
    item = textwrap.indent(card, "    ")
    card = "type: grid\ncards:\n  - " + item[4:]
print(card, end="")
