"""Real artwork/ASS ink checks for a reviewed, original-size close-up layout."""
from pathlib import Path
import hashlib
from PIL import Image, ImageOps


def validate_visible_fit(placement, width, height, band, proof, *, text_fingerprint=None):
    from .teacher_sticker import TeacherStickerError, resolve_account_asset
    if not str(placement.get('placementZone', '')).endswith('-nearchin'):
        return False
    if (width, height) != (1080, 1920) or band != 'standard':
        raise TeacherStickerError('近下巴布局必须保留1080P原字幕位置')
    if not isinstance(proof, dict):
        raise TeacherStickerError('近下巴布局缺少真实PNG/ASS可见边缘预检')
    asset = resolve_account_asset(['四柱八字号'])
    if proof.get('assetSha256') != asset['assetSha256'] or proof.get('assetAlphaThreshold') != 16:
        raise TeacherStickerError('贴片可见边缘证据与原素材不一致')
    if any(proof.get(k) != value for k, value in {
        'subtitleMarginV':480, 'fontSize':85, 'maxLines':1, 'maxCharsPerLine':13, 'outlineSafetyPx':5}.items()):
        raise TeacherStickerError('近下巴布局不得修改字幕位置、字号或换行规则')
    for prefix in ('preview', 'subtitleInk', 'subtitleAss'):
        path = Path(str(proof.get(prefix+'Path') or ''))
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != proof.get(prefix+'Sha256'):
            raise TeacherStickerError('贴片实际ASS预检文件缺失或指纹已变')
    if text_fingerprint is not None and proof.get('approvedTextFingerprint') != text_fingerprint:
        raise TeacherStickerError('字幕预检与当前人工批准文字不一致')
    from .config import ROOT
    bounds = Image.open(ROOT/asset['assetPath']).getchannel('A').point(lambda x:255 if x>=16 else 0).getbbox()
    ink_image = Image.open(proof['subtitleInkPath'])
    if ink_image.size != (width, height):
        raise TeacherStickerError('ASS预检画布与交付画布不一致')
    ink = ImageOps.grayscale(ink_image).point(lambda x:255 if x>=20 else 0).getbbox()
    if list(bounds or []) != proof.get('nativeVisibleBounds') or list(ink or []) != proof.get('subtitleInkBounds'):
        raise TeacherStickerError('真实PNG/ASS可见边缘与预检报告不一致')
    if (placement['width'],placement['height']) != (430,252):
        raise TeacherStickerError('近下巴布局必须使用贴片原尺寸')
    if not ink or placement['y']+bounds[3] > ink[1]-5:
        raise TeacherStickerError('老师贴片可见边缘与原位字幕字形重叠')
    return True
