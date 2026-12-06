export default function PrivacyPolicy() {
  return (
    <div className="min-h-screen bg-gray-50 py-12 px-4 sm:px-6 lg:px-8">
      <div className="max-w-3xl mx-auto bg-white p-8 border border-gray-200 shadow-sm">
        <h1 className="text-3xl font-bold text-gray-900 mb-6">Privacy Policy</h1>
        <p className="text-sm text-gray-500 mb-6">Last updated: December 1, 2026</p>

        <div className="space-y-4 text-gray-700 text-sm leading-relaxed">
          <p>
            Welcome to <strong>Complete Trade Auto</strong> ("we", "our", or "us"). This privacy policy explains how we handle data when delivering Ethereum SMC market analysis and trade signals via our dashboard and Telegram bot.
          </p>

          <h2 className="text-lg font-semibold text-gray-900 mt-4">1. Information We Collect</h2>
          <p>
            When you connect your Telegram chat with our bot, only your Telegram chat ID is used to deliver automated ETH SMC signal alerts and market intelligence updates.
          </p>

          <h2 className="text-lg font-semibold text-gray-900 mt-4">2. How We Use Your Information</h2>
          <ul className="list-disc pl-5 space-y-1">
            <li>Deliver real-time ETH SMC trade signals and follow-up updates (entry zone touched, TP/SL hit, invalidation) via Telegram.</li>
            <li>Log signal outcomes internally to track win rate, average risk-to-reward ratio, and drawdown.</li>
          </ul>

          <h2 className="text-lg font-semibold text-gray-900 mt-4">3. Data Security & Sharing</h2>
          <p>
            API tokens and credentials are stored securely in environment variables and are never shared with third parties.
          </p>
        </div>
      </div>
    </div>
  )
}
