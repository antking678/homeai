"""Turn spoken times into datetimes (local time zone). Small models get dates wrong, so the assistant passes the
user's words through and the platform does the arithmetic.

English:  tomorrow 3pm · today at 15:00 · tonight 8 · next Friday 9am · this Sunday 10:00 · Monday at noon
          in 3 days · in 2 hours · 30 minutes from now · Dec 7 3:30pm · December 7th at 8pm · 12/7 10am ·
          12/7/2026 · the 25th · the 3rd of next month · 8pm (today, or tomorrow if past)
Chinese:  明天 15:00 · 明天下午三点 · 周一 08:00 · 下周三 下午3点半 · 3天后 · 2小时后 · 12月7日 晚上8点 · 25号
ISO:      2026-12-07T15:00:00-08:00 · 2026-12-07 15:00
"Monday" means the next Monday (today if it is Monday and the time is still ahead). No time given → 09:00.
Returns None when it cannot tell (the API then asks the model to rephrase).
"""
import datetime as dt
import re

CN = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
WD = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}


def _num(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + CN[s[1]]
    if "十" in s:
        a, b = s.split("十")
        return CN[a] * 10 + (CN[b] if b else 0)
    return CN[s]


def _time(s: str):
    """从字符串里找出时:分，返回 (h, m) 或 None。"""
    m = re.search(r"(\d{1,2})[:：](\d{2})", s)
    if m:
        h, mi = int(m[1]), int(m[2])
    else:
        m = re.search(r"([0-9零一二两三四五六七八九十]{1,3})\s*[点时](半|([0-9零一二三四五六七八九十]{1,3})分?)?", s)
        if not m:
            return None
        h = _num(m[1])
        mi = 30 if m[2] == "半" else (_num(m[3]) if m[3] else 0)
    if re.search(r"下午|晚上|傍晚|今晚|明晚", s) and h < 12:
        h += 12
    if "中午" in s and h < 11:
        h += 12
    if "凌晨" in s and h == 12:
        h = 0
    return (h, mi) if 0 <= h < 24 and 0 <= mi < 60 else None


EN_WD = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
EN_MONTH = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
EN_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "half an": 0.5}
WD_RE = r"(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|sday|urday)?\b"


def _en_time(s: str):
    """(h, m) from English text, or None."""
    if re.search(r"\bnoon\b|\bmidday\b", s):
        return (12, 0)
    if re.search(r"\bmidnight\b", s):
        return (0, 0)
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])", s)
    if m:
        h, mi = int(m[1]), int(m[2] or 0)
        if h > 12:
            return None
        h = h % 12 + (12 if m[3].startswith("p") else 0)
        return (h, mi) if mi < 60 else None
    m = re.search(r"\b(\d{1,2})\s*o'?clock\b", s) or re.search(r"(?:\bat|@)\s*(\d{1,2})(?::(\d{2}))?\b(?!\s*(?:/|-|th|st|nd|rd))", s)
    if m:
        h, mi = int(m[1]), int(m.group(2) or 0) if m.lastindex and m.lastindex >= 2 else 0
    else:
        m = re.search(r"(?<![\d/-])(\d{1,2}):(\d{2})(?![\d/])", s)
        if not m:
            m = re.search(r"\b(?:tonight|morning|afternoon|evening)\s+(?:at\s+)?(\d{1,2})\b", s)
            if not m:
                return None
            h, mi = int(m[1]), 0
        else:
            h, mi = int(m[1]), int(m[2])
    if re.search(r"afternoon|evening|tonight|\bnight\b", s) and h < 12:
        h += 12
    elif h < 7 and not re.search(r"morning|\bam\b", s) and not re.search(r"(?<![\d/-])\d{1,2}:\d{2}", s):
        h += 12  # "at 3" for an appointment means 3 pm
    return (h, mi) if 0 <= h < 24 and 0 <= mi < 60 else None


def _parse_en(s: str, now: dt.datetime):
    """English phrases. Returns a datetime, None (not English / no date found), or False (English but invalid)."""
    tz = now.tzinfo
    hm = _en_time(s)
    m = re.search(r"\bin\s+(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|half an)\s*"
                  r"(day|hour|hr|min|minute|week)s?\b|\b(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)\s*"
                  r"(day|hour|hr|min|minute|week)s?\s+(?:from now|later)\b", s)
    if m:
        n_raw, unit = (m[1], m[2]) if m[1] else (m[3], m[4])
        n = float(n_raw) if n_raw.isdigit() else EN_NUM[n_raw]
        if unit in ("day", "week"):
            base = now + dt.timedelta(days=n * (7 if unit == "week" else 1))
            h, mi = hm or (9, 0)
            return base.replace(hour=h, minute=mi, second=0, microsecond=0)
        delta = dt.timedelta(hours=n) if unit in ("hour", "hr") else dt.timedelta(minutes=n)
        return (now + delta).replace(second=0, microsecond=0)
    h, mi = hm or (9, 0)
    day = None
    # month name: Dec 7, December 7th, 7 Dec, Dec 7 2026
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s*(\d{4}))?", s) \
        or re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b(?:,?\s*(\d{4}))?", s)
    if m:
        a, b, y = m.groups()
        mon, d = (EN_MONTH[a[:3]], int(b)) if not a.isdigit() else (EN_MONTH[b[:3]], int(a))
        try:
            day = dt.date(int(y) if y else now.year, mon, d)
        except ValueError:
            return False
        if not y and day < now.date():
            day = day.replace(year=day.year + 1)
    # US numeric: 12/7, 12/7/2026, 12/7/26
    if day is None:
        m = re.search(r"(?<![\d:])(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?![\d:])", s)
        if m:
            y = int(m[3]) + (2000 if m[3] and len(m[3]) == 2 else 0) if m[3] else now.year
            try:
                day = dt.date(y, int(m[1]), int(m[2]))
            except ValueError:
                return False
            if not m[3] and day < now.date():
                day = day.replace(year=y + 1)
    # the 25th / on the 3rd of next month
    if day is None:
        m = re.search(r"\b(?:the\s+)?(\d{1,2})(st|nd|rd|th)\b", s)
        if m:
            n = int(m[1])
            y, mo = now.year, now.month
            if re.search(r"next month", s):
                y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
            for _ in range(13):
                try:
                    cand = dt.date(y, mo, n)
                    if (cand, (h, mi)) > (now.date(), (now.hour, now.minute)):
                        day = cand
                        break
                except ValueError:
                    pass
                y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    if day is None:
        for word, off in (("day after tomorrow", 2), ("tomorrow", 1), ("tmrw", 1), ("today", 0), ("tonight", 0), ("this evening", 0),
                          ("this afternoon", 0), ("this morning", 0)):
            if re.search(rf"\b{word}\b", s):
                day = now.date() + dt.timedelta(days=off)
                break
    if day is None:
        m = re.search(r"\b(next|this|coming)?\s*" + WD_RE, s)
        if m:
            target = EN_WD[m[2][:3]]
            today = now.date()
            if m[1] == "next":
                monday = today - dt.timedelta(days=today.weekday()) + dt.timedelta(weeks=1)
                day = monday + dt.timedelta(days=target)
            elif m[1] == "this":
                day = today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=target)
                if day < today:
                    day += dt.timedelta(days=7)
            else:
                ahead = (target - today.weekday()) % 7
                day = today + dt.timedelta(days=ahead)
                if ahead == 0 and (h, mi) <= (now.hour, now.minute):
                    day += dt.timedelta(days=7)
    if day is None:
        if hm is None:
            return None
        day = now.date()
        if (h, mi) <= (now.hour, now.minute):
            day += dt.timedelta(days=1)
    return dt.datetime(day.year, day.month, day.day, h, mi, tzinfo=tz)


def repeat_of(text: str) -> str:
    """'every Monday 8am' / 'daily' / '每周一' → weekly / daily / … ('' when no repeat)."""
    s = str(text or "").lower()
    for words, rep in ((("每天", "每日", "每晚", "每早", "every day", "everyday", "daily", "every night", "every morning",
                         "every evening", "each day"), "daily"),
                       (("每周", "每星期", "每个星期", "每礼拜", "every week", "weekly", "each week"), "weekly"),
                       (("每月", "每个月", "every month", "monthly", "each month"), "monthly"),
                       (("每年", "every year", "yearly", "annually", "each year"), "yearly")):
        if any(w in s for w in words):
            return rep
    if re.search(r"\bevery\s+" + WD_RE, s):
        return "weekly"
    return ""


def parse(text, now: dt.datetime | None = None) -> dt.datetime | None:
    if text is None:
        return None
    if isinstance(text, dt.datetime):
        return text
    s = str(text).strip()
    if not s:
        return None
    now = now or dt.datetime.now().astimezone()
    tz = now.tzinfo
    # 1. ISO 格式
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T", 1) if re.match(r"\d{4}-\d{2}-\d{2} \d", s) else s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=tz)
    except ValueError:
        pass
    if re.search(r"[a-zA-Z]", s) or re.fullmatch(r"[\d/:\s]+", s) and "/" in s:
        r = _parse_en(re.sub(r"\s+", " ", s.lower()), now)
        if r is not None:
            return r or None
    hm = _time(s)
    # 2. N 天/小时/分钟后
    m = re.search(r"([0-9零一二两三四五六七八九十]+)\s*(个)?\s*(天|小时|钟头|分钟)[之以]?后", s)
    if m:
        n = _num(m[1])
        if m[3] == "天":
            base = now + dt.timedelta(days=n)
            h, mi = hm or (9, 0)
            return base.replace(hour=h, minute=mi, second=0, microsecond=0)
        return (now + (dt.timedelta(hours=n) if m[3] in ("小时", "钟头") else dt.timedelta(minutes=n))).replace(second=0, microsecond=0)
    h, mi = hm or (9, 0)
    day = None
    # 3. 具体日期：2026-12-07 / 12-07 / 12月7日 / 12/7
    m = re.search(r"(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})[日号]?", s)
    if m:
        y = int(m[1]) if m[1] else now.year
        try:
            day = dt.date(y, int(m[2]), int(m[3]))
        except ValueError:
            return None
        if not m[1] and day < now.date():
            day = day.replace(year=y + 1)
    # 3b. 只有几号：本月这一天，已过就下个月
    if day is None:
        s2 = re.sub(r"每个?月|这个?月|本月", " ", s)
        next_month = bool(re.search(r"下个?月", s2))
        s2 = re.sub(r"下个?月", " ", s2)
        m = re.search(r"(?<![\d月/-])([0-9一二三四五六七八九十]{1,3})\s*[号日](?!程)", s2)
        if m and not re.search(r"[周星期礼拜][日天]", s2[max(0, m.start() - 2):m.end()]):
            n = _num(m[1])
            y, mo = now.year, now.month
            if next_month:
                y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
            for _ in range(13):
                try:
                    cand = dt.date(y, mo, n)
                    if (cand, (h, mi)) > (now.date(), (now.hour, now.minute)):
                        day = cand
                        break
                except ValueError:
                    pass
                y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    # 4. 今天/明天/后天/大后天
    if day is None:
        for word, off in (("大后天", 3), ("后天", 2), ("明天", 1), ("明早", 1), ("明晚", 1), ("今天", 0), ("今晚", 0), ("今早", 0)):
            if word in s:
                day = now.date() + dt.timedelta(days=off)
                break
    # 5. 周几
    if day is None:
        m = re.search(r"(下下|下个?|这个?|本)?\s*(?:周|星期|礼拜)([一二三四五六日天1-7])", s)
        if m:
            target = WD[m[2]]
            today = now.date()
            if m[1] and m[1].startswith("下下"):
                monday = today - dt.timedelta(days=today.weekday()) + dt.timedelta(weeks=2)
                day = monday + dt.timedelta(days=target)
            elif m[1] and m[1].startswith("下"):
                monday = today - dt.timedelta(days=today.weekday()) + dt.timedelta(weeks=1)
                day = monday + dt.timedelta(days=target)
            elif m[1]:  # 这周/本周
                day = today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=target)
            else:  # 最近的下一个
                ahead = (target - today.weekday()) % 7
                day = today + dt.timedelta(days=ahead)
                if ahead == 0 and (h, mi) <= (now.hour, now.minute):
                    day += dt.timedelta(days=7)
    if day is None:
        if hm is None:
            return None
        # 只有时间：今天；已过则明天
        day = now.date()
        if (h, mi) <= (now.hour, now.minute):
            day += dt.timedelta(days=1)
    return dt.datetime(day.year, day.month, day.day, h, mi, tzinfo=tz)


if __name__ == "__main__":
    now = dt.datetime(2026, 12, 5, 10, 0).astimezone()  # a Saturday
    for t in ["tomorrow 3pm", "tomorrow at 15:00", "tonight 8", "next friday 9am", "this sunday 10:00", "monday at noon",
              "in 3 days", "in 2 hours", "30 minutes from now", "dec 7 3:30pm", "December 7th at 8pm", "12/7 10am",
              "12/7/2027", "the 25th", "the 3rd of next month 10am", "8pm", "at 3", "every monday 8am", "Saturday 9:30",
              "in half an hour", "6:30am tomorrow", "blah",
              "明天 15:00", "明天下午三点", "后天15:00", "周一 08:00", "周一早上8点", "下周三 下午3点半", "这周日 10:00",
              "3天后", "2小时后", "12-20 10:00", "12月7日 晚上8点", "2026-12-07T15:00:00-08:00", "2026-12-07 15:00",
              "20:00", "8点", "随便", "星期六 9点", "周六 9点", "每个月1号 9点", "25号", "下个月3号 10点", "周日 10点", "星期日"]:
        print(f"{t:28} → {parse(t, now)}")
