# Example prompts

Once the server is registered with Claude Code / Claude Desktop (see README
"Connecting to Claude Code"), try prompts like:

- "Give me a health summary for the WEST region fleet."
- "Which devices are showing anomalous utilization or signal degradation right now?"
- "For the worst anomaly you found, forecast when it will breach capacity."
- "Show me all CRITICAL incidents from the last 30 days."
- "Walk me through: find the fleet's most at-risk device, explain why, and estimate how many days until it breaches capacity."

The last prompt is a good demo of multi-tool chaining -- it should call
`query_device_anomalies`, then `forecast_capacity_breach` on the top result,
without you specifying the device ID yourself.
