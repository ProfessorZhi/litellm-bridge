import os
from typing import Final

from litellm.proxy.utils import get_custom_url

url_to_redirect_to = os.getenv("PROXY_BASE_URL", "")
server_root_path: Final = os.getenv("SERVER_ROOT_PATH", "")
if server_root_path != "":
    url_to_redirect_to += server_root_path
url_to_redirect_to += "/login"
new_ui_login_url: Final = get_custom_url("", "ui/login")


def build_ui_login_form(
    show_deprecation_banner: bool = False,
    hide_default_credentials_hint: bool = False,
    base_url: str = "",
    error_message: str = "",
    prefill_username: str = "",
) -> str:
    import html

    # Route fallback login Feishu button through jddg Generic OIDC SSO (PKCE)
    feishu_login_url = f"{base_url.rstrip('/')}/sso/key/generate"
    error_html: Final = (
        f'<div class="error-banner" role="alert">{html.escape(error_message)}</div>'
        if error_message
        else ""
    )
    escaped_username: Final = html.escape(prefill_username, quote=True)
    banner_html: Final = (
        f"""
        <div class="deprecation-banner">
            <strong>Deprecated:</strong> Logging in with username and password on this page is deprecated.
            Please use the <a href="{new_ui_login_url}">new login page</a> instead.
            This page will be dedicated to signing in via SSO in the future.
        </div>
        """
        if show_deprecation_banner
        else ""
    )

    # LITELLM-UI-001: Apple HIG 风格紧凑分组文档入口（无论是否配置 UI_PASSWORD 均展示）
    _ = hide_default_credentials_hint
    ext_arrow_svg: Final = (
        '<svg class="guide-arrow" width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true">'
        '<path d="M3.5 8.5L8.5 3.5M8.5 3.5H4.25M8.5 3.5V7.75" stroke="currentColor" stroke-width="1.35" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    info_box_html: Final = f"""
        <div class="guide-box" role="region" aria-label="使用指南与配置教程">
            <div class="guide-header">使用指南 &amp; 配置教程</div>
            <a href="https://fjdynamics.feishu.cn/docx/Q78CdjB3vooAMGx68zhcerJwnve" target="_blank" rel="noopener noreferrer" class="guide-featured">
                <span class="guide-main">
                    <span class="guide-dot" style="background:#3B82F6"></span>
                    <span class="guide-title">LiteLLM 使用指南</span>
                </span>
                <span class="guide-meta">模型与排障{ext_arrow_svg}</span>
            </a>
            <div class="guide-grid">
                <a href="https://fjdynamics.feishu.cn/wiki/Lul8wmoCki6NqYkCf9fcsr0gnBh?from=from_copylink" target="_blank" rel="noopener noreferrer" class="guide-chip">
                    <span class="guide-dot" style="background:#D97757"></span>
                    <span class="guide-title">Claude Code</span>
                    {ext_arrow_svg}
                </a>
                <a href="https://fjdynamics.feishu.cn/wiki/AaWawVDUziMxJXkmeh0cA8dYnmx?from=from_copylink" target="_blank" rel="noopener noreferrer" class="guide-chip">
                    <span class="guide-dot" style="background:#10A37F"></span>
                    <span class="guide-title">Codex</span>
                    {ext_arrow_svg}
                </a>
                <a href="https://fjdynamics.feishu.cn/wiki/Ltyaw1xIPiPa70kGoJGc5baOnGb?from=from_copylink" target="_blank" rel="noopener noreferrer" class="guide-chip">
                    <span class="guide-dot" style="background:#7C3AED"></span>
                    <span class="guide-title">WorkBuddy</span>
                    {ext_arrow_svg}
                </a>
                <a href="https://fjdynamics.feishu.cn/wiki/L0NvweBtEiNuMHklv2hcSxMOnRh?from=from_copylink" target="_blank" rel="noopener noreferrer" class="guide-chip">
                    <span class="guide-dot" style="background:#0EA5E9"></span>
                    <span class="guide-title">DeepSeek Harness</span>
                    {ext_arrow_svg}
                </a>
            </div>
        </div>
        """

    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>LiteLLM Login</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, sans-serif;
            background-color: #f8fafc;
            margin: 0;
            padding: 20px;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            color: #333;
        }}

        form {{
            background-color: #fff;
            padding: 40px;
            border-radius: 8px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1);
            width: 450px;
            max-width: 100%;
        }}
        
        .logo-container {{
            text-align: center;
            margin-bottom: 30px;
        }}
        
        .logo {{
            font-size: 24px;
            font-weight: 600;
            color: #1e293b;
        }}
        
        h2 {{
            margin: 0 0 10px;
            color: #1e293b;
            font-size: 28px;
            font-weight: 600;
            text-align: center;
        }}
        
        .subtitle {{
            color: #64748b;
            margin: 0 0 20px;
            font-size: 16px;
            text-align: center;
        }}

        .guide-box {{
            background-color: #f8fafc;
            border: 1px solid rgba(15, 23, 42, 0.08);
            border-radius: 12px;
            padding: 12px;
            margin: 16px 0 22px;
        }}

        .guide-header {{
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.02em;
            color: #64748b;
            margin: 0 0 10px 2px;
        }}

        .guide-featured {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            padding: 9px 12px;
            margin-bottom: 8px;
            border-radius: 9px;
            background-color: #ffffff;
            border: 1px solid rgba(15, 23, 42, 0.08);
            box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
            color: #0f172a;
            text-decoration: none;
            transition: background-color 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
        }}

        .guide-main {{
            display: inline-flex;
            align-items: center;
            gap: 8px;
            min-width: 0;
        }}

        .guide-meta {{
            display: inline-flex;
            align-items: center;
            gap: 4px;
            font-size: 12px;
            font-weight: 500;
            color: #64748b;
            flex-shrink: 0;
        }}

        .guide-grid {{
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 7px;
        }}

        .guide-chip {{
            display: flex;
            align-items: center;
            gap: 7px;
            padding: 8px 10px;
            border-radius: 9px;
            background-color: #ffffff;
            border: 1px solid rgba(15, 23, 42, 0.07);
            box-shadow: 0 1px 2px rgba(15, 23, 42, 0.02);
            color: #1e293b;
            text-decoration: none;
            transition: background-color 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
        }}

        .guide-title {{
            font-size: 13px;
            font-weight: 500;
            line-height: 1.3;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }}

        .guide-dot {{
            width: 7px;
            height: 7px;
            border-radius: 50%;
            flex-shrink: 0;
        }}

        .guide-arrow {{
            margin-left: auto;
            color: #94a3b8;
            flex-shrink: 0;
            transition: color 0.15s ease, transform 0.15s ease;
        }}

        .guide-featured:hover,
        .guide-chip:hover {{
            background-color: #ffffff;
            border-color: rgba(59, 130, 246, 0.35);
            box-shadow: 0 2px 6px rgba(15, 23, 42, 0.06);
            text-decoration: none;
        }}

        .guide-featured:hover .guide-arrow,
        .guide-chip:hover .guide-arrow {{
            color: #2563eb;
            transform: translate(1px, -1px);
        }}

        .guide-featured:focus,
        .guide-chip:focus {{
            outline: none;
        }}

        .guide-featured:focus-visible,
        .guide-chip:focus-visible {{
            outline: none;
            border-color: #3b82f6;
            box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.22);
        }}

        @media (max-width: 420px) {{
            .guide-grid {{
                grid-template-columns: 1fr;
            }}
        }}

        label {{
            display: block;
            margin-bottom: 8px;
            font-weight: 500;
            color: #334155;
            font-size: 14px;
        }}
        
        .required {{
            color: #dc2626;
            margin-left: 2px;
        }}

        input[type="text"],
        input[type="password"] {{
            width: 100%;
            padding: 10px 14px;
            margin-bottom: 20px;
            box-sizing: border-box;
            border: 1px solid #e2e8f0;
            border-radius: 6px;
            font-size: 15px;
            color: #1e293b;
            background-color: #fff;
            transition: border-color 0.2s, box-shadow 0.2s;
        }}
        
        input[type="text"]:focus,
        input[type="password"]:focus {{
            outline: none;
            border-color: #3b82f6;
            box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.2);
        }}

        .toggle-password {{
            display: flex;
            align-items: center;
            margin-top: -15px;
            margin-bottom: 20px;
        }}
        
        .toggle-password input[type="checkbox"] {{
            margin-right: 8px;
            vertical-align: middle;
            width: 16px;
            height: 16px;
        }}
        
        .toggle-password label {{
            margin-bottom: 0;
            font-size: 14px;
            cursor: pointer;
            line-height: 1;
        }}

        input[type="submit"] {{
            background-color: #6466E9;
            color: #fff;
            cursor: pointer;
            font-weight: 500;
            border: none;
            padding: 10px 16px;
            transition: background-color 0.2s;
            border-radius: 6px;
            margin-top: 10px;
            font-size: 14px;
            width: 100%;
        }}

        input[type="submit"]:hover {{
            background-color: #4138C2;
        }}
        
        a {{
            color: #3b82f6;
            text-decoration: none;
        }}

        a:hover {{
            text-decoration: underline;
        }}
        
        code {{
            background-color: #f1f5f9;
            padding: 2px 4px;
            border-radius: 4px;
            font-family: monospace;
            font-size: 13px;
            color: #334155;
        }}
        
        .help-text {{
            color: #64748b;
            font-size: 14px;
            margin-top: -12px;
            margin-bottom: 20px;
        }}

        .sso-section {{
            margin-top: 30px;
            padding-top: 20px;
            border-top: 1px solid #e2e8f0;
        }}

        .sso-button {{
            display: block;
            padding: 12px 16px;
            background-color: #3370ff;
            color: #fff;
            text-align: center;
            text-decoration: none;
            border-radius: 6px;
            font-weight: 500;
            transition: background-color 0.2s;
            margin-top: 10px;
        }}

        .sso-button:hover {{
            background-color: #2856c6;
            text-decoration: none;
        }}

        .sso-button svg {{
            vertical-align: middle;
            margin-right: 8px;
        }}


        .deprecation-banner {{
            background-color: #fee2e2;
            border: 1px solid #ef4444;
            color: #991b1b;
            padding: 14px 16px;
            border-radius: 6px;
            margin-bottom: 20px;
            font-size: 14px;
            line-height: 1.5;
        }}

        .error-banner {{
            background-color: #fef2f2;
            border: 1px solid #f87171;
            color: #991b1b;
            padding: 12px 14px;
            border-radius: 6px;
            margin-bottom: 18px;
            font-size: 14px;
            line-height: 1.5;
        }}

        .deprecation-banner a {{
            color: #991b1b;
            font-weight: 600;
            text-decoration: underline;
        }}
    </style>
</head>
<body>
    <form action="{url_to_redirect_to}" method="post">
        {banner_html}
        <div class="logo-container">
            <div class="logo">
                🚅 LiteLLM
            </div>
        </div>
        <h2>Login</h2>
        {info_box_html}
        {error_html}
        <label for="username">Username<span class="required">*</span></label>
        <input type="text" id="username" name="username" required placeholder="Enter your username" autocomplete="username" value="{escaped_username}">
        
        <label for="password">Password<span class="required">*</span></label>
        <input type="password" id="password" name="password" required placeholder="Enter your password" autocomplete="current-password">
        <div class="toggle-password">
            <input type="checkbox" id="show-password" onclick="togglePasswordVisibility()">
            <label for="show-password">Show password</label>
        </div>
        <input type="submit" value="Login">
        <div class="sso-section">
            <a href="{feishu_login_url}" class="sso-button">
                <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
                    <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-1 17.93c-3.95-.49-7-3.85-7-7.93 0-.62.08-1.21.21-1.79L9 15v1c0 1.1.9 2 2 2v1.93zm6.9-2.54c-.26-.81-1-1.39-1.9-1.39h-1v-3c0-.55-.45-1-1-1H8v-2h2c.55 0 1-.45 1-1V7h2c1.1 0 2-.9 2-2v-.41c2.93 1.19 5 4.06 5 7.41 0 2.08-.8 3.97-2.1 5.39z"/>
                </svg>
                通过飞书登录
            </a>
        </div>
    </form>
    <script>
        function togglePasswordVisibility() {{
            var passwordField = document.getElementById("password");
            passwordField.type = passwordField.type === "password" ? "text" : "password";
        }}
    </script>
</body>
</html>
"""
