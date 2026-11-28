"""Look up and download media using yt-dlp."""

import warnings

warnings.filterwarnings("ignore", message=".*character detection dependency.*")

import yt_dlp as yt_dlp  # noqa: E402

from ..netguard import _ip_is_public as _ip_is_public  # noqa: E402
from ..netguard import guard_url as guard_url  # noqa: E402
from .engine import Downloader as Downloader  # noqa: E402
from .errors import _LOGGER as _LOGGER  # noqa: E402
from .errors import map_error as map_error  # noqa: E402
from .fallbacks import _X_MIRRORS as _X_MIRRORS  # noqa: E402
from .fallbacks import _twimg as _twimg  # noqa: E402
from .fallbacks import x_info_from_mirror as x_info_from_mirror  # noqa: E402
from .fallbacks import x_status_id as x_status_id  # noqa: E402
from .models import AUDIO_EXTS as AUDIO_EXTS  # noqa: E402
from .models import AUDIO_FORMATS as AUDIO_FORMATS  # noqa: E402
from .models import VIDEO_EXTS as VIDEO_EXTS  # noqa: E402
from .models import Choice as Choice  # noqa: E402
from .models import DownloadResult as DownloadResult  # noqa: E402
from .models import MediaInfo as MediaInfo  # noqa: E402
from .models import ProgressState as ProgressState  # noqa: E402
from .models import extra_digest as extra_digest  # noqa: E402
from .models import normalize_section as normalize_section  # noqa: E402
from .models import parse_time as parse_time  # noqa: E402
from .models import section_bounds as section_bounds  # noqa: E402
from .options import direct_candidate as direct_candidate  # noqa: E402
from .postprocess import LOCAL_DEMUXERS as LOCAL_DEMUXERS  # noqa: E402
from .postprocess import guard_ytdlp_postprocessing as guard_ytdlp_postprocessing  # noqa: E402
from .postprocess import harden_inputs as harden_inputs  # noqa: E402
from .postprocess import harden_ytdlp_command as harden_ytdlp_command  # noqa: E402
from .postprocess import pp_hardening_args as pp_hardening_args  # noqa: E402
from .sites import _is_reddit_host as _is_reddit_host  # noqa: E402
from .sites import _is_youtube_host as _is_youtube_host  # noqa: E402
from .user_args import parse_user_args as parse_user_args  # noqa: E402
