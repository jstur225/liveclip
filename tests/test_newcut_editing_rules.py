import json
import subprocess

import pytest
from PIL import Image

from pipeline.config import FFMPEG_BIN, NODE_EXE, ROOT


def test_short_pause_fills_only_the_final_video_tail():
    graph = run_node("""
      import {buildFilterGraph} from './scripts/runtime/cli/render-semantic-plan.mjs';
      const timeline = [{kind:'body',durationMs:1000}, {kind:'body',durationMs:1000}];
      const video = {width:128,height:224,fps:30,sampleRate:48000,channelLayout:'mono',
                     reviewDraftShortSide:720};
      const clip = {cleanup:{shortPauseAudit:{count:1}}};
      console.log(JSON.stringify(buildFilterGraph({timeline},clip,video,null)));
    """)
    assert graph.count('tpad=') == 1
    assert 'fps=30.000,tpad=stop_mode=clone:stop=3,trim=end_frame=60' in graph
    # Simulate a decoder that supplies two fewer pictures at the tail.
    args = [str(FFMPEG_BIN), '-v', 'error', '-filter_complex_threads', '1']
    for frames in (30, 28):
        args += ['-f', 'lavfi', '-i',
                 f'color=s=128x224:r=30,trim=end_frame={frames}[out0];'
                 'sine=sample_rate=48000:duration=1[out1]']
    result = subprocess.check_output(args + [
        '-filter_complex', graph, '-map', '[vout]', '-map', '[aout]',
        '-threads', '1', '-f', 'framemd5', '-'], text=True)
    frames = [line for line in result.splitlines() if line.startswith('0,')]
    assert len(frames) == 60


def test_static_sticker_reuses_one_png_and_remains_visible_at_video_end(tmp_path):
    """PNG EOF must neither truncate the movie nor allocate a cloned-frame queue."""
    import io
    video = tmp_path / 'source.mp4'
    sticker = tmp_path / 'sticker.png'
    output = tmp_path / 'output.mp4'
    Image.new('RGBA', (48, 48), (0, 255, 0, 255)).save(sticker)
    subprocess.run([str(FFMPEG_BIN), '-y', '-loglevel', 'error', '-f', 'lavfi', '-i',
        'color=c=black:s=128x224:r=10:d=3', '-f', 'lavfi', '-i',
        'sine=frequency=440:sample_rate=44100:duration=3', '-c:v', 'libx264',
        '-preset', 'ultrafast', '-threads', '1', '-c:a', 'aac', '-shortest', str(video)], check=True)
    graph = run_node("""
      import {buildFilterGraph} from './scripts/runtime/cli/render-semantic-plan.mjs';
      const timeline=[{kind:'body',durationMs:3000},{kind:'body',durationMs:3000}];
      const video={width:128,height:224,fps:10,sampleRate:44100,channelLayout:'mono',reviewDraftShortSide:720};
      const clip={reviewDraft:{},cleanup:{seamSmoothing:{audioFadeMs:0}}};
      console.log(JSON.stringify(buildFilterGraph({timeline,outputDurationMs:6000},clip,video,null,
        {width:48,height:48,x:0,y:400})));
    """)
    assert 'tpad=' not in graph and 'stop_mode=clone' not in graph
    subprocess.run([str(FFMPEG_BIN), '-y', '-loglevel', 'error', '-filter_complex_threads', '1',
        '-threads', '1', '-i', str(video), '-threads', '1', '-i', str(video), '-i', str(sticker),
        '-filter_complex', graph, '-map', '[vout]', '-map', '[aout]', '-c:v', 'libx264',
        '-preset', 'ultrafast', '-threads', '1', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(output)], check=True)
    for at in (0.4, 5.7):
        image_bytes = subprocess.check_output([str(FFMPEG_BIN), '-loglevel', 'error', '-ss', str(at),
            '-i', str(output), '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', '-threads', '1', '-'])
        frame = Image.open(io.BytesIO(image_bytes)).convert('RGB')
        red, green, blue = frame.getpixel((10, 410))
        assert green > 180 and red < 50 and blue < 50


@pytest.mark.parametrize('flag,message', [('--formal-preview','需要当前人工终稿批准计划'),
                                        ('--plan-only','仅用于720P草稿静态预检')])
def test_static_preview_flags_cannot_accept_unapproved_formal_input(tmp_path,flag,message):
    source=tmp_path/'source.json';source.write_text(json.dumps({'result':{'utterances':[]}}),encoding='utf-8')
    plan=tmp_path/'plan.json';plan.write_text(json.dumps([{'index':1,'title':'测试标题','titleLines':['测试标题'],
        'startUtteranceIndex':0,'endUtteranceIndex':0}]),encoding='utf-8')
    result=subprocess.run([str(NODE_EXE),'scripts/newcut.mjs','render','--video',str(tmp_path/'unused.mp4'),
        '--transcript',str(source),'--plan',str(plan),'--output',str(tmp_path/'out'),flag,'true'],cwd=ROOT,
        capture_output=True,text=True,encoding='utf-8')
    assert result.returncode!=0 and message in result.stderr
    assert not list(tmp_path.rglob('*.mp4'))


def run_node(source: str) -> dict:
    result = subprocess.check_output(
        [str(NODE_EXE), "--input-type=module", "-e", source],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
    )
    return json.loads(result)


def test_legacy_word_gap_cleaner_uses_new_threshold_and_keeps_no_pause():
    payload = run_node(r"""
      import { buildCleanupPlan } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const words = [
        { text: '就', startMs: 0, endMs: 100 },
        { text: '就', startMs: 150, endMs: 250 },
        { text: '开始', startMs: 2000, endMs: 2300 },
      ];
      const result = buildCleanupPlan(words, { startMs: 0, endMs: 2500 });
      console.log(JSON.stringify(result));
    """)

    assert [item["type"] for item in payload["removals"]] == ["pause"]
    assert payload["config"]["maxPauseMs"] == 1000
    assert payload["config"]["keepPauseMs"] == 0
    assert payload["removals"][0]["startMs"] == 250
    assert payload["removals"][0]["endMs"] == 2000


def test_manual_deletion_closes_new_over_one_second_stitch_silence():
    payload = run_node(r"""
      import { closeManualRemovalSeams } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const words = [
        { text: '言', startMs: 171280, endMs: 172570 },
        { text: '绝', startMs: 172870, endMs: 174130 },
        { text: '不', startMs: 175310, endMs: 176150 },
        { text: '不', startMs: 176890, endMs: 178690 },
      ];
      const result = closeManualRemovalSeams(words, [{
        startMs: 172870, endMs: 176150, reason: '人工删除两句',
      }], 1000);
      console.log(JSON.stringify(result));
    """)

    assert payload[0]["startMs"] == 172570
    assert payload[0]["endMs"] == 176890
    assert payload[0]["seamCleanup"]["stitchedNoSpeechMs"] == 1040
    assert payload[0]["seamCleanup"]["comparison"] == "strictly_greater"


def test_manual_deletion_keeps_exactly_one_second_stitch_silence():
    payload = run_node(r"""
      import { closeManualRemovalSeams } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const words = [
        { text: '前', startMs: 0, endMs: 1000 },
        { text: '删', startMs: 1400, endMs: 2400 },
        { text: '后', startMs: 3000, endMs: 4000 },
      ];
      const result = closeManualRemovalSeams(words, [{
        startMs: 1400, endMs: 2400, reason: '人工删除一句',
      }], 1000);
      console.log(JSON.stringify(result));
    """)

    assert payload[0]["startMs"] == 1400
    assert payload[0]["endMs"] == 2400
    assert "seamCleanup" not in payload[0]


def test_tiny_residual_island_next_to_confirmed_silence_is_removed():
    payload = run_node(r"""
      import { buildCleanupPlan } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const result = buildCleanupPlan([], { startMs: 157000, endMs: 163000 }, {
        autoDetect: false,
        maxResidualIslandMs: 150,
        removeSourceRangesMs: [
          { startMs: 157290, endMs: 159990, reason: '飞书人工终稿删除字幕行' },
          { startMs: 160111, endMs: 161663,
            reason: 'FSMN-VAD 与波形共同确认无语音停顿 1552ms' },
        ],
      });
      console.log(JSON.stringify(result));
    """)

    assert len(payload["removals"]) == 1
    assert payload["removals"][0]["startMs"] == 157290
    assert payload["removals"][0]["endMs"] == 161663
    assert payload["removals"][0]["residualIslandCleanup"]["bridgedGapMs"] == 121


def test_cleanup_does_not_bridge_across_verified_speech_island():
    payload = run_node(r"""
      import { buildCleanupPlan } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const result = buildCleanupPlan([], { startMs: 2130000, endMs: 2143000 }, {
          autoDetect: false,
          maxResidualIslandMs: 150,
          removeSourceRangesMs: [
            { startMs: 2133590, endMs: 2141000,
              reason: 'FSMN-VAD 与波形共同确认无语音停顿' },
            { startMs: 2141100, endMs: 2143000, reason: '人工删除字幕行' },
          ],
          protectedSpeechIslands: [{ startMs: 2140950, endMs: 2141150 }],
      });
      console.log(JSON.stringify(result));
    """)

    assert len(payload["removals"]) == 2
    assert payload["removals"][0]["endMs"] == 2141000
    assert payload["removals"][1]["startMs"] == 2141100
    assert all("residualIslandCleanup" not in item for item in payload["removals"])


def test_refined_timeline_preserves_subframe_protected_audio_in_hook_and_body():
    result = run_node(r"""
      import { buildEditTimeline } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const range = { startMs: 0, endMs: 1000 };
      const removals = [{ startMs: 200, endMs: 450 }, { startMs: 485, endMs: 700 }];
      console.log(JSON.stringify(buildEditTimeline({
        bodyRange: range, hookRange: range, removals, minKeptSpanMs: 1, transitionDurationMs: 0,
      })));
    """)
    assert [s["kind"] for s in result["timeline"] if s["durationMs"] == 35] == ["hook", "body"]


def test_approved_caption_crossing_media_cut_keeps_every_character():
    payload = run_node(r"""
      import {
        mapApprovedSubtitlesToOutput,
        validateApprovedSubtitleCompleteness,
      } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const utterances = [{
        rawIndex: 37, text: '你的职场节奏，', startMs: 66910, endMs: 69650,
        words: [...'你的职场节奏'].map((text, index) => ({
          text,
          startMs: [66910, 67366, 67823, 68280, 68736, 69193][index],
          endMs: [67366, 67823, 68280, 68736, 69193, 69650][index],
        })),
      }];
      const approved = [{
        utteranceIndex: 37, sourceStartMs: 66910, sourceEndMs: 69650,
        sourceSpans: [{ startMs: 66910, endMs: 69650 }], text: '你的职场节奏，',
      }];
      const timeline = [{
        kind: 'body', sourceStartMs: 68556, sourceEndMs: 69650,
        outputStartMs: 0, outputEndMs: 1094,
      }];
      const mapped = mapApprovedSubtitlesToOutput(approved, utterances, timeline);
      const audit = validateApprovedSubtitleCompleteness(approved, mapped);
      console.log(JSON.stringify({ mapped, audit }));
    """)

    assert "".join(token["text"] for token in payload["mapped"]) == "你的职场节奏，"
    assert payload["audit"]["status"] == "passed"


def test_fixed_size_subtitles_split_into_single_line_timed_events():
    payload = run_node(r"""
      import { captionsToAss, groupCaptions } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const text = '这是一个用于验证固定字号双行字幕不会继续横向溢出的完整句子';
      const words = [{
        text, displayText: text, part: 'body', utteranceIndex: 0,
        outputStartMs: 0, outputEndMs: 3200,
      }];
      const captions = groupCaptions(words);
      const ass = captionsToAss(captions, { width: 1080, height: 1920 }, {
        title: 'D1不应出现在画面标题里', titleLines: ['一个比较长的飞书正式标题'],
        durationMs: 3200,
      });
      const dialogues = ass.split('\n').filter(line => line.startsWith('Dialogue: 0'));
      console.log(JSON.stringify({ captions, dialogues, ass }));
    """)

    assert len(payload["captions"]) >= 1
    assert len(payload["captions"]) >= 2
    assert all(len(caption["text"]) <= 13 for caption in payload["captions"])
    assert all(r"\N" not in line for line in payload["dialogues"])
    title_lines = [line for line in payload["ass"].splitlines()
                   if line.startswith("Dialogue: 1")]
    assert len(title_lines) == 2
    assert all(r"\N" not in line for line in title_lines)
    default_style = next(line for line in payload["ass"].splitlines()
                         if line.startswith("Style: Default"))
    assert ",85," in default_style

    title_style = next(line for line in payload["ass"].splitlines()
                       if line.startswith("Style: Title"))
    assert title_style.split(",")[1] == "NotoSerifCJKsc-Black"
    title_font_size = int(title_style.split(",")[2])
    # 纯函数仍保留估算兜底；正式CLI会用libass试绘后传入实测字号。
    assert title_font_size == 137


def test_disabled_title_has_no_ass_event_and_is_a_valid_semantic_plan():
    payload = run_node(r"""
      import { captionsToAss, validateSemanticPlan } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const plan = [{
        index: 1, title: '　不需要渲染标题　', titleLines: [],
        teacherSticker: null,
        startUtteranceIndex: 0, endUtteranceIndex: 0,
        approvedSubtitles: [{ utteranceIndex: 0, sourceStartMs: 0, sourceEndMs: 1000, text: '字幕' }],
      }];
      validateSemanticPlan(plan);
      const ass = captionsToAss([], { width: 1080, height: 1920 }, {
        title: '', titleLines: [], durationMs: 1000,
      });
      console.log(JSON.stringify({ titleEvents: ass.split('\n').filter(line => line.startsWith('Dialogue: 1')).length }));
    """)

    assert payload["titleEvents"] == 0


def test_caption_scheduler_merges_short_interjections_and_never_overlaps():
    payload = run_node(r"""
      import { groupCaptions } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const phrase = [...'按现在的这个基本上的这个'];
      const words = [{
        text: '嗯', displayText: '嗯，', part: 'body', segmentIndex: 1,
        segmentOutputStartMs: 1000, segmentOutputEndMs: 6000,
        utteranceIndex: 10, outputStartMs: 1000, outputEndMs: 1150,
      }, ...phrase.map((text, index) => ({
        text, displayText: text, part: 'body', segmentIndex: 1,
        segmentOutputStartMs: 1000, segmentOutputEndMs: 6000,
        utteranceIndex: 11,
        outputStartMs: 1160 + index * 150,
        outputEndMs: 1310 + index * 150,
      }))];
      const captions = groupCaptions(words);
      const overlaps = captions.slice(0, -1).filter(
        (caption, index) => caption.endMs > captions[index + 1].startMs
      );
      console.log(JSON.stringify({ captions, overlaps }));
    """)

    assert payload["overlaps"] == []
    assert all(caption["text"] != "嗯" for caption in payload["captions"])
    assert payload["captions"][0]["text"].startswith("嗯")
    assert all(caption["endMs"] > caption["startMs"]
               for caption in payload["captions"])


def test_caption_events_are_confined_to_hook_and_body_segments():
    payload = run_node(r"""
      import { groupCaptions } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const words = [
        {
          text: '高', displayText: '高光', part: 'hook', segmentIndex: 0,
          segmentOutputStartMs: 0, segmentOutputEndMs: 1000,
          utteranceIndex: 39, outputStartMs: 760, outputEndMs: 1000,
        },
        {
          text: '正', displayText: '正文', part: 'body', segmentIndex: 1,
          segmentOutputStartMs: 1000, segmentOutputEndMs: 3000,
          utteranceIndex: 6, outputStartMs: 1000, outputEndMs: 1280,
        },
      ];
      const captions = groupCaptions(words);
      console.log(JSON.stringify({ captions }));
    """)

    hook, body = payload["captions"]
    assert hook["endMs"] <= 1000
    assert body["startMs"] >= 1000
    assert hook["endMs"] <= body["startMs"]


def test_approved_caption_mode_preserves_visible_spaces_and_punctuation():
    payload = run_node(r"""
      import { captionsToAss, groupCaptions } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const text = '原因是摩 合成本?';
      const words = [...text].map((character, index) => ({
        text: character, displayText: character, part: 'body', segmentIndex: 0,
        segmentOutputStartMs: 0, segmentOutputEndMs: 2000,
        utteranceIndex: 31, outputStartMs: index * 100, outputEndMs: (index + 1) * 100,
      }));
      const config = {
        preserveCaptionPunctuation: true, maxCharsPerLine: 13, maxLines: 1,
      };
      const captions = groupCaptions(words, config);
      const ass = captionsToAss(captions, { width: 1080, height: 1920 }, config);
      console.log(JSON.stringify({ captions, ass }));
    """)

    assert "".join(item["text"] for item in payload["captions"]) == "原因是摩 合成本?"
    assert "原因是摩 合成本?" in payload["ass"]


def test_edited_text_distribution_skips_compressed_pause_without_losing_characters():
    payload = run_node(r"""
      import {
        distributeTextAcrossSourceSpans,
        intersectSourceSpansWithTimeline,
      } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const timeline = [
        { kind: 'body', sourceStartMs: 0, sourceEndMs: 400,
          outputStartMs: 0, outputEndMs: 400 },
        { kind: 'body', sourceStartMs: 1600, sourceEndMs: 3000,
          outputStartMs: 400, outputEndMs: 1800 },
      ];
      const spans = intersectSourceSpansWithTimeline(
        [{ startMs: 0, endMs: 3000 }], timeline);
      const tokens = distributeTextAcrossSourceSpans('罗汉的果位啊', spans);
      console.log(JSON.stringify({ spans, tokens }));
    """)

    assert payload["spans"] == [
        {"startMs": 0, "endMs": 400},
        {"startMs": 1600, "endMs": 3000},
    ]
    assert "".join(token["text"] for token in payload["tokens"]) == "罗汉的果位啊"
    assert len(payload["tokens"]) == 6
    assert all(not (400 < token["startMs"] < 1600)
               for token in payload["tokens"])


def test_edited_pinyin_stays_in_one_caption_across_a_removed_retake():
    payload = run_node(r"""
      import {
        mapApprovedSubtitlesToOutput, groupCaptions,
      } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const text = '12月运cheng来了。戊土的小伙伴，这段时间表达力想法的吸引力可能会比较出彩。';
      const approved = [{ utteranceIndex: 0, text,
        sourceStartMs: 3880, sourceEndMs: 14740,
        sourceSpans: [{ startMs: 3880, endMs: 5829 },
                      { startMs: 7500, endMs: 14740 }] }];
      const timeline = [
        { kind: 'body', sourceStartMs: 3880, sourceEndMs: 5829,
          outputStartMs: 0, outputEndMs: 1949 },
        { kind: 'body', sourceStartMs: 7500, sourceEndMs: 14740,
          outputStartMs: 1949, outputEndMs: 9189 },
      ];
      const words = mapApprovedSubtitlesToOutput(
        approved, [{ rawIndex: 0, text: '修改前的原字幕', words: [] }], timeline);
      const captions = groupCaptions(words, { maxCharsPerLine: 13 });
      console.log(JSON.stringify({ text, words, captions }));
    """)
    assert any(word["text"] == "cheng" for word in payload["words"])
    assert sum("cheng" in caption["text"] for caption in payload["captions"]) == 1
    assert "".join(word["text"] for word in payload["words"]) == payload["text"]
    assert all(len(caption["text"]) <= 13 for caption in payload["captions"])
    assert all(word["outputStartMs"] < word["outputEndMs"] for word in payload["words"])


def test_caption_split_does_not_leave_single_character_before_punctuation():
    payload = run_node(r"""
      import { groupCaptions } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const tokens = ['哎，', '9', '.', '9', '块', '还', '是', '1', '9', '.', '9', '块，',
                      '就', '教', '你', '怎', '么', '把', '被', '子', '叠', '成', '方', '块'];
      const words = tokens.map((text, index) => ({
        text, displayText: text, part: 'body', segmentIndex: 0,
        segmentOutputStartMs: 0, segmentOutputEndMs: 6000,
        utteranceIndex: 42,
        outputStartMs: index * 180,
        outputEndMs: (index + 1) * 180,
      }));
      const captions = groupCaptions(words);
      console.log(JSON.stringify({ captions }));
    """)

    assert all(caption["text"] != "块" for caption in payload["captions"])
    assert all(len(caption["text"]) >= 2 for caption in payload["captions"])


def test_explicit_measured_title_font_size_overrides_estimate():
    payload = run_node(r"""
      import { captionsToAss } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const ass = captionsToAss([], { width: 1080, height: 1920 }, {
        title: '知识付费的黄金时代过去了么？',
        titleLines: ['知识付费的黄金时代过去了么？'],
        titleFontSize: 181,
        durationMs: 1000,
      });
      console.log(JSON.stringify({ ass }));
    """)
    title_style = next(line for line in payload["ass"].splitlines()
                       if line.startswith("Style: Title"))
    assert int(title_style.split(",")[2]) == 181


def test_delivery_canvas_normalizes_all_subtitle_bands_for_any_portrait_source():
    payload = run_node(r"""
      import { deliveryCanvasForVideo } from './scripts/runtime/cli/render-semantic-plan.mjs';
      import { captionsToAss } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const sources = [
        { width: 2160, height: 3840 },
        { width: 1080, height: 1920 },
        { width: 720, height: 1280 },
      ];
      const margins = [480, 576, 672];
      const results = sources.flatMap(source => margins.map(expectedMargin => {
          const canvas = deliveryCanvasForVideo(source);
          const ass = captionsToAss([], canvas, { marginV: expectedMargin });
          const style = ass.split('\n').find(line => line.startsWith('Style: Default'));
          return {
            source,
            canvas,
            playResX: Number(ass.match(/PlayResX: (\d+)/)[1]),
            playResY: Number(ass.match(/PlayResY: (\d+)/)[1]),
            fontSize: Number(style.split(',')[2]),
            marginV: Number(style.split(',')[21]),
          };
        }));
      console.log(JSON.stringify(results));
    """)

    assert len(payload) == 9
    for item in payload:
        assert item["canvas"] == {"width": 1080, "height": 1920}
        assert item["playResX"] == 1080
        assert item["playResY"] == 1920
        assert item["fontSize"] == 85
        assert item["marginV"] in {480, 576, 672}
    assert [item["marginV"] for item in payload] == [480, 576, 672] * 3


def test_delivery_canvas_normalizes_landscape_source():
    payload = run_node(r"""
      import { deliveryCanvasForVideo } from './scripts/runtime/cli/render-semantic-plan.mjs';
      console.log(JSON.stringify(deliveryCanvasForVideo({ width: 3840, height: 2160 })));
    """)

    assert payload == {"width": 1920, "height": 1080}


@pytest.mark.skipif(not FFMPEG_BIN.exists(), reason="项目 ffmpeg 未安装")
@pytest.mark.parametrize("source_size", ["2160x3840", "1080x1920"])
@pytest.mark.parametrize("margin_v", [480, 576, 672])
def test_ass_subtitle_band_pixel_position_survives_source_scaling(
        tmp_path, source_size, margin_v):
    payload = run_node(f"""
      import {{ captionsToAss }} from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const ass = captionsToAss([
        {{ startMs: 0, endMs: 1000, text: 'TEST BAND' }},
      ], {{ width: 1080, height: 1920 }}, {{
        fontName: 'Arial',
        fontSize: 85,
        marginV: {margin_v},
      }});
      console.log(JSON.stringify({{ ass }}));
    """)
    ass_path = tmp_path / "band.ass"
    frame_path = tmp_path / "frame.png"
    ass_path.write_text(payload["ass"], encoding="utf-8")
    subprocess.run([
        str(FFMPEG_BIN), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=black:s={source_size}:r=1:d=1",
        "-vf", "scale=1080:1920,ass=band.ass",
        "-frames:v", "1", str(frame_path),
    ], cwd=tmp_path, check=True)

    with Image.open(frame_path).convert("RGB") as rendered:
        visible_rows = [
            y for y in range(rendered.height)
            if any(max(rendered.getpixel((x, y))) >= 180
                   for x in range(rendered.width))
        ]
    assert visible_rows
    actual_bottom_margin = 1920 - max(visible_rows) - 1
    assert actual_bottom_margin == pytest.approx(margin_v, abs=20)


def test_explicit_single_line_measurement_layout_never_auto_wraps_long_title():
    payload = run_node(r"""
      import { captionsToAss } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const line = '顿悟是渐修的质变，不是凭空而来：';
      const ass = captionsToAss([], { width: 6480, height: 3840 }, {
        title: line,
        titleLines: [line],
        titleLineLayouts: [{ text: line, fontSize: 120, x: 3240, y: 1920 }],
        durationMs: 1000,
      });
      console.log(JSON.stringify({ ass }));
    """)

    title_lines = [line for line in payload["ass"].splitlines()
                   if line.startswith("Dialogue: 1")]
    assert len(title_lines) == 1
    assert r"\N" not in title_lines[0]
    assert "顿悟是渐修的质变，不是凭空而来" in title_lines[0]
    assert "顿悟是渐修的质变，不是凭空而来：" not in title_lines[0]


def test_title_strips_edge_punctuation_used_as_display_boundary():
    payload = run_node(r"""
      import { captionsToAss } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const ass = captionsToAss([], { width: 1080, height: 1920 }, {
        title: '知识付费的黄金时代过去了么？',
        titleLines: ['知识付费的黄金时代过去了么？'],
        durationMs: 1000,
      });
      console.log(JSON.stringify({ ass }));
    """)

    title_lines = [line for line in payload["ass"].splitlines()
                   if line.startswith("Dialogue: 1")]
    visible_text = "".join(line.split("}", 1)[1] for line in title_lines)
    assert visible_text == "知识付费的黄金时代过去了么"
    assert "？" not in "".join(title_lines)


def test_title_uses_independent_line_sizes_and_only_highlights_exact_phrase():
    payload = run_node(r"""
      import { captionsToAss } from './scripts/runtime/packages/newcut-core/src/index.mjs';
      const ass = captionsToAss([], { width: 1080, height: 1920 }, {
        title: '知识付费的黄金时代过去了么？',
        titleLines: ['知识付费的', '黄金时代过去了么？'],
        titleHighlightPhrase: '黄金时代',
        titleLineLayouts: [
          { text: '知识付费的', fontSize: 164, x: 540, y: 187 },
          { text: '黄金时代过去了么？', fontSize: 91, x: 540, y: 390 },
        ],
        durationMs: 1000,
      });
      console.log(JSON.stringify({ ass }));
    """)
    title_lines = [line for line in payload["ass"].splitlines()
                   if line.startswith("Dialogue: 1")]
    assert len(title_lines) == 2
    assert r"\fs164" in title_lines[0]
    assert r"\fs91" in title_lines[1]
    assert r"\N" not in "".join(title_lines)
    assert r"{\c&H0038E8FF&}黄金时代{\c&H00FFFFFF&}过去了么" in title_lines[1]
    assert "？" not in title_lines[1]
    assert "知识付费的{\\c" not in title_lines[0]
