# VHS demo tape (https://github.com/charmbracelet/vhs)
# Generate GIF/MP4 with: vhs assets/demo.tape

Output assets/demo.gif
Set FontSize 15
Set Width 1040
Set Height 620
Set Theme "TokyoNight"
Set Padding 18

Type "# 1. Audit your Docker sandbox & hardening posture"
Enter
Sleep 600ms
Type "mini-swe-mcp doctor"
Enter
Sleep 2.5s

Type "# 2. Compare 2-tool schema overhead vs typical 20-tool MCP servers"
Enter
Sleep 600ms
Type "python benchmarks/token_overhead.py"
Enter
Sleep 2.5s

Type "# 3. Start local stdio mode for Claude Desktop, Claude Code, Cursor, or VS Code"
Enter
Sleep 600ms
Type "mini-swe-mcp stdio --workspace ~/mcp-workspace --read-only --help"
Enter
Sleep 2.5s
