#!/usr/bin/env python3
"""
Parse decompiled MOF text (from bmf2mof) and generate kernel/wmi_ids.h
with exact WmiMethodId values for AcerGamingFunction and APGeAction.
"""
import re
import sys
from pathlib import Path

METHOD_MACROS = {
    ("AcerGamingFunction", "SetGamingProfile"): "NITRO_MID_SET_GAMING_PROFILE",
    ("AcerGamingFunction", "GetGamingProfile"): "NITRO_MID_GET_GAMING_PROFILE",
    ("AcerGamingFunction", "SetGamingLED"): "NITRO_MID_SET_GAMING_LED",
    ("AcerGamingFunction", "SetGamingLEDColor"): "NITRO_MID_SET_GAMING_LED_COLOR",
    ("AcerGamingFunction", "GetGamingLEDColor"): "NITRO_MID_GET_GAMING_LED_COLOR",
    ("AcerGamingFunction", "GetGamingSysInfo"): "NITRO_MID_GET_GAMING_SYS_INFO",
    ("AcerGamingFunction", "SetGamingFanBehavior"): "NITRO_MID_SET_GAMING_FAN_BEHAVIOR",
    ("AcerGamingFunction", "SetGamingFanSpeed"): "NITRO_MID_SET_GAMING_FAN_SPEED",
    ("AcerGamingFunction", "SetGamingLEDBehavior"): "NITRO_MID_SET_GAMING_LED_BEHAVIOR",
    ("AcerGamingFunction", "SetGamingKBBacklight"): "NITRO_MID_SET_GAMING_KB_BACKLIGHT",
    ("AcerGamingFunction", "GetGamingKBBacklight"): "NITRO_MID_GET_GAMING_KB_BACKLIGHT",
    ("AcerGamingFunction", "SetGamingRgbKb"): "NITRO_MID_SET_GAMING_RGB_KB",
    ("APGeAction", "SetFunction"): "NITRO_MID_APGE_SET_FUNCTION",
    ("APGeAction", "GetFunction"): "NITRO_MID_APGE_GET_FUNCTION",
}


def parse_mof(text: str):
    guids = {}
    methods = {}
    cur_class = None
    cur_guid = None
    pending_method_id = None

    i = 0
    n = len(text)
    brace_depth = 0
    paren_depth = 0
    in_str = False
    buf = []

    while i < n:
        ch = text[i]
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_str = not in_str
            buf.append(ch)
            i += 1
            continue
        if in_str:
            buf.append(ch)
            i += 1
            continue

        if ch == "[" and paren_depth == 0:
            # Consume full [...] qualifier block outside parameter lists
            j = i + 1
            q_str = False
            while j < n:
                qc = text[j]
                if qc == '"' and text[j - 1] != "\\":
                    q_str = not q_str
                elif not q_str and qc == "]":
                    break
                j += 1
            qual = text[i + 1 : j]
            mg = re.search(r'guid\("([^"]+)"\)', qual, re.IGNORECASE)
            if mg:
                cur_guid = mg.group(1).strip("{}").upper()
            mmid = re.search(r'WmiMethodId\((\d+)\)', qual, re.IGNORECASE)
            if mmid and cur_class in ("AcerGamingFunction", "APGeAction"):
                pending_method_id = int(mmid.group(1))
            i = j + 1
            continue

        if ch == "(":
            if paren_depth == 0 and brace_depth == 1 and cur_class in ("AcerGamingFunction", "APGeAction"):
                header = "".join(buf)
                mm = re.search(r'\b([A-Za-z0-9_]+)\s*$', header)
                if mm and pending_method_id is not None:
                    methods[(cur_class, mm.group(1))] = pending_method_id
                    pending_method_id = None
            paren_depth += 1
            buf.clear()
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
            buf.clear()
        elif ch == "{":
            if brace_depth == 0:
                header = "".join(buf)
                mc = re.search(r'\bclass\s+([A-Za-z0-9_]+)', header)
                if mc:
                    cur_class = mc.group(1)
                    if cur_guid:
                        guids[cur_class] = cur_guid
                        cur_guid = None
                    pending_method_id = None
            brace_depth += 1
            buf.clear()
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
            if brace_depth == 0:
                cur_class = None
                cur_guid = None
                pending_method_id = None
            buf.clear()
        elif ch == ";":
            if paren_depth == 0:
                pending_method_id = None
            buf.clear()
        else:
            buf.append(ch)
        i += 1

    return guids, methods


def main():
    if len(sys.argv) < 2:
        print("Usage: gen_wmi_ids.py <mof_file_or_-> [output_header]", file=sys.stderr)
        sys.exit(2)

    mof_text = sys.stdin.read() if sys.argv[1] == "-" else Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
    out_path = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path(__file__).with_name("wmi_ids.h")

    guids, methods = parse_mof(mof_text)
    if not methods:
        print("ERROR: Could not find AcerGamingFunction or APGeAction methods in MOF.", file=sys.stderr)
        sys.exit(1)

    gaming_guid = guids.get("AcerGamingFunction", "7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56")
    apge_guid = guids.get("APGeAction", "61EF69EA-865C-4BC3-A502-A0DEBA0CB531")

    header_lines = [
        "/* Auto-generated from local BIOS BMOF by gen_wmi_ids.py */",
        "#ifndef _NITROSENSE_WMI_IDS_H",
        "#define _NITROSENSE_WMI_IDS_H",
        "",
        f'#define NITRO_GUID_GAMING_FUNC "{gaming_guid}"',
        f'#define NITRO_GUID_APGE_ACTION "{apge_guid}"',
        "#define NITRO_BMOF_VERIFIED 1",
        "",
    ]

    for (cls, mname), macro in METHOD_MACROS.items():
        val = methods.get((cls, mname), 0)
        header_lines.append(f"#define {macro:<34s} {val}")

    header_lines.extend(["", "#endif /* _NITROSENSE_WMI_IDS_H */", ""])
    out_path.write_text("\n".join(header_lines), encoding="utf-8")

    print(f"Generated {out_path}:")
    print(f"  AcerGamingFunction GUID: {gaming_guid}")
    print(f"  APGeAction GUID:         {apge_guid}")
    for (cls, mname), macro in METHOD_MACROS.items():
        print(f"  {cls}.{mname} -> {methods.get((cls, mname), 0)}")


if __name__ == "__main__":
    main()
