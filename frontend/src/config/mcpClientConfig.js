/**
 * The generated MCP client configuration — the SINGLE place its shape lives.
 *
 * Keep the launch command in sync with mcp/README.md and API_DOCS.md.
 *
 * The token always rides in `env`, never in `args`: a command line is readable
 * by every process on the machine and lands in shell history. The panel URL
 * comes from the editable field in the UI.
 */
export const MCP_CLIENT_LAUNCH = {
  command: 'uvx',
  args: ['fabricator-panel-mcp']
}

export const MCP_TOKEN_PLACEHOLDER = 'YOUR_TOKEN_HERE'

export function buildMcpClientConfig({ url, token } = {}) {
  return {
    mcpServers: {
      fabricator: {
        command: MCP_CLIENT_LAUNCH.command,
        args: [...MCP_CLIENT_LAUNCH.args],
        env: {
          FABRICATOR_URL: url || '',
          FABRICATOR_TOKEN: token || MCP_TOKEN_PLACEHOLDER
        }
      }
    }
  }
}
