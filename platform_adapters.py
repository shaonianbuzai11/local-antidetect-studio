"""Platform creator-studio adapters for automated content distribution."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PlatformAdapter:
    name: str
    publish_url: str
    login_indicators: list[str] = field(default_factory=list)
    file_input_selectors: list[str] = field(default_factory=list)
    title_selectors: list[str] = field(default_factory=list)
    body_selectors: list[str] = field(default_factory=list)
    draft_btn_selectors: list[str] = field(default_factory=list)
    publish_btn_selectors: list[str] = field(default_factory=list)
    notes: str = ""


PLATFORM_ADAPTERS: dict[str, PlatformAdapter] = {
    "TikTok": PlatformAdapter(
        name="TikTok",
        publish_url="https://www.tiktok.com/tiktokstudio/upload",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div[contenteditable="true"]', 'div.public-DraftEditor-content'],
        draft_btn_selectors=['button:has-text("Save draft")', 'button:has-text("存草稿")'],
        publish_btn_selectors=['button:has-text("Post")', 'button:has-text("发布")'],
        notes="支持视频上传与描述/标签填充",
    ),
    "YouTube": PlatformAdapter(
        name="YouTube",
        publish_url="https://studio.youtube.com/",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['#textbox[aria-label*="title" i]', '#textbox'],
        body_selectors=['#description-textarea #textbox'],
        publish_btn_selectors=['#done-button'],
        notes="YouTube Studio 上传界面",
    ),
    "Instagram": PlatformAdapter(
        name="Instagram",
        publish_url="https://www.instagram.com/",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['textarea[aria-label*="caption" i]', 'div[aria-label*="caption" i][contenteditable="true"]'],
        publish_btn_selectors=['button:has-text("Share")', 'button:has-text("分享")'],
        notes="网页版创建帖子入口",
    ),
    "X (Twitter)": PlatformAdapter(
        name="X (Twitter)",
        publish_url="https://x.com/compose/post",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div[data-testid="tweetTextarea_0"]'],
        publish_btn_selectors=['button[data-testid="tweetButton"]'],
        notes="图文/视频推文发布",
    ),
    "抖音": PlatformAdapter(
        name="抖音",
        publish_url="https://creator.douyin.com/creator-micro/content/upload",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]', 'input.semi-input'],
        body_selectors=['div.zone-container[contenteditable="true"]', 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("暂存离开")', 'button:has-text("存草稿")'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="抖音创作者服务平台",
    ),
    "小红书": PlatformAdapter(
        name="小红书",
        publish_url="https://creator.xiaohongshu.com/publish/publish",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="填写标题"]', 'input.d-text'],
        body_selectors=['div#post-textarea', 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("暂存离开")'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="小红书创作服务平台",
    ),
    "Bilibili": PlatformAdapter(
        name="Bilibili",
        publish_url="https://member.bilibili.com/platform/upload/video/frame",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]'],
        body_selectors=['div.ql-editor[contenteditable="true"]', 'textarea'],
        draft_btn_selectors=['span:has-text("存草稿")', 'button:has-text("存草稿")'],
        publish_btn_selectors=['span:has-text("立即投稿")', 'button:has-text("立即投稿")'],
        notes="B站创作中心投稿页",
    ),
    "视频号": PlatformAdapter(
        name="视频号",
        publish_url="https://channels.weixin.qq.com/platform/post/create",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div.input-editor[contenteditable="true"]', 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("保存草稿")'],
        publish_btn_selectors=['button:has-text("发表")'],
        notes="微信视频号助手（需先扫码登录并保持Cookie）",
    ),
    "公众号": PlatformAdapter(
        name="公众号",
        publish_url="https://mp.weixin.qq.com/",
        title_selectors=['input#title'],
        body_selectors=['div#edui1_iframeholder', 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("保存为草稿")'],
        publish_btn_selectors=['button:has-text("发表")'],
        notes="微信公众号后台",
    ),
    "知乎": PlatformAdapter(
        name="知乎",
        publish_url="https://zhuanlan.zhihu.com/write",
        title_selectors=['textarea[placeholder*="请输入标题"]'],
        body_selectors=['div.public-DraftEditor-content[contenteditable="true"]'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="知乎专栏写作页",
    ),
    "微博": PlatformAdapter(
        name="微博",
        publish_url="https://weibo.com/",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['textarea[placeholder*="有什么新鲜事"]'],
        publish_btn_selectors=['button:has-text("发送")'],
        notes="微博网页版发布框",
    ),
    "小宇宙": PlatformAdapter(
        name="小宇宙",
        publish_url="https://podcaster.xiaoyuzhoufm.com/",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]'],
        body_selectors=['div[contenteditable="true"]', 'textarea'],
        notes="小宇宙播客创作者后台",
    ),
    "喜马拉雅": PlatformAdapter(
        name="喜马拉雅",
        publish_url="https://studio.ximalaya.com/",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]'],
        body_selectors=['textarea', 'div[contenteditable="true"]'],
        notes="喜马拉雅创作中心",
    ),
    "知识星球": PlatformAdapter(
        name="知识星球",
        publish_url="https://wx.zsxq.com/",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div[contenteditable="true"]', 'textarea'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="知识星球网页端",
    ),
}


def get_adapter(platform: str) -> PlatformAdapter:
    return PLATFORM_ADAPTERS.get(
        platform,
        PlatformAdapter(
            name=platform,
            publish_url="https://whoer.net/",
            file_input_selectors=['input[type="file"]'],
            title_selectors=['input[type="text"]'],
            body_selectors=['div[contenteditable="true"]', 'textarea'],
            notes="通用网页适配器",
        ),
    )
