import re
from dataclasses import dataclass, field


@dataclass
class Question:
    """A single question extracted from a review page."""

    number: int
    stem: str
    answer: str = ''
    status: str = 'parsed'
    options: dict[str, str] = field(default_factory=dict)
    question_type: str = ''
    category: str = ''
    explanation: str = ''
    my_answer: str = ''
    image_urls: dict[str, list[str]] = field(default_factory=dict, repr=False)


def clean_raw_answer(raw_answer: str) -> str:
    cleaned = re.sub(r'我的答案\s*[：:].*', '', raw_answer, flags=re.S).strip()
    return re.sub(r'^正确答案\s*[：:]\s*', '', cleaned).strip()


def infer_heading_type(heading_text: str) -> str:
    if '单选' in heading_text:
        return 'single'
    if '多选' in heading_text:
        return 'multiple'
    if '判断' in heading_text:
        return 'judgment'
    if '填空' in heading_text:
        return 'fill'
    if any(keyword in heading_text for keyword in (
        '简答', '论述', '名词解释', '材料', '计算', '分析', '主观', '问答', '大题'
    )):
        return 'big'
    return ''


class XXTError(RuntimeError):
    """Base error for failures a command-line user can act on."""


class CourseUnavailableError(XXTError):
    """The selected course does not expose a compatible page."""


class LoginError(XXTError):
    """Authentication failed or returned an unsupported response."""


class SessionExpiredError(XXTError):
    """A request requires a fresh authenticated session."""


class ExportError(XXTError):
    """An export configuration or file cannot be produced."""
