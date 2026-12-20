import type { CapacitorConfig } from '@capacitor/cli'

const config: CapacitorConfig = {
  appId: 'com.tripplanner.companion',
  appName: '行旅计划',
  webDir: 'dist',
  // Bridge method payloads can contain passwords and bearer tokens. Never log them.
  loggingBehavior: 'none'
  // Intentionally no server.url: native builds package the local Vite dist.
}

export default config
