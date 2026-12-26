# claude-chat-recall

A [Claude Code](https://claude.com/claude-code) skill that lets Claude search your past claude.ai chats.

Claude Code can't see the conversations you've had on claude.ai. This skill makes a searchable archive on your computer from claude.ai's own data export, so you can ask things like:

- "Check my claude.ai chats for what I decided about the database"
- "Find the claude.ai chat where I asked about bike repairs"
- "Look up my claude.ai chat about the login bug, then help me fix it here"

This is an unofficial hobby project, built with Claude Code. It is not made or endorsed by Anthropic.

## Install

You need Claude Code and Python 3.8 or later. There is nothing else to install.

**With Git,** on macOS or Linux, or in PowerShell on Windows:

```
git clone https://github.com/crjonte-spec/claude-chat-recall "$HOME/.claude/skills/claude-chat-recall"
```

**Without Git:** choose **Code > Download ZIP** on this page and unzip it. Rename the folder to `claude-chat-recall` and move it into `.claude/skills` in your user folder, making `skills` if it isn't there. You should end up with `.claude/skills/claude-chat-recall/SKILL.md`.

## Use

1. On claude.ai or in Claude Desktop, go to **Settings > Privacy > Export data**. Open the link you are emailed within 24 hours, and leave what it downloads in your Downloads folder.
2. Start a new Claude Code session and say which browser you use for claude.ai: "Import my claude.ai chats. I use Chrome."
3. Ask about any past chat. Mention claude.ai so that Claude knows where to look, or start your message with `/claude-chat-recall`.

You don't need to unzip anything. claude.ai may give you a small `manifest-....json` file instead of your chats. Claude then opens the links in it in your browser, where you need to be signed in to claude.ai, and imports what they download.

**To add newer chats,** export again. Claude picks up the new file, adds new chats and updates the ones you continued.

## Limits

- There is no live connection to claude.ai. Claude sees only what was in your last export.
- Search matches words, not meaning. Claude tries related words too, but it can still miss a chat that puts things differently. Names and specific topics work best.
- Written messages, chat titles and attachment text are searchable. Images, Claude's thinking, and documents or code that Claude made as separate files or artifacts are not.
- Search doesn't work well in languages written without spaces between words, such as Chinese, Japanese and Thai.
- It keeps to one claude.ai account. If you use more than one, Claude asks before adding chats from another.
- It works in Claude Code on your computer, not in cloud sessions or on claude.ai.
- If claude.ai changes its export format, imports may stop working until this skill is updated.

## Privacy

- Your chats are stored unencrypted in `claude-chat-archive` in your user folder. The skill does not upload the archive anywhere.
- What Claude looks up is sent to Anthropic as part of your session, like any file Claude Code reads.
- To save space in the conversation, Claude reads only the messages around a match unless it needs more.
- Chats you delete on claude.ai stay in the archive until you ask Claude to start it fresh from a new export.
- Anyone can make a file that looks like an export. The skill only takes in exports from the account you started with, but don't download "Claude exports" from other people.
- To remove everything, delete `claude-chat-archive`, the skill folder, and your downloaded exports and `manifest` files. Claude Code also keeps a record of its own sessions, which can include parts of chats it read.
- Never post your exports, manifests or archive in an issue. They hold your private chats, or links to them.

## Development

`chats.py` does the work and uses only the Python standard library. `SKILL.md` tells Claude when and how to use it. To run the tests, which use made-up chats:

```
python -m unittest discover -s tests
```

## License

[MIT](LICENSE)
