const path = require('path');
require('dotenv').config({ path: path.resolve(__dirname, '..', '.env') });
const fs = require('fs');
const path = require('path');
const { google } = require('googleapis');

const CLIENT_ID = process.env.GOOGLE_CLIENT_ID || '';
const CLIENT_SECRET = process.env.GOOGLE_CLIENT_SECRET || '';
const REDIRECT_URI = process.env.GOOGLE_REDIRECT_URI || 'http://localhost';
const TOKEN_PATH = path.join(__dirname, 'google_token.json');

if (!CLIENT_ID || !CLIENT_SECRET) {
  console.error('Faltam GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET no .env');
  process.exit(1);
}

const oauth2Client = new google.auth.OAuth2(CLIENT_ID, CLIENT_SECRET, REDIRECT_URI);
const scopes = ['https://www.googleapis.com/auth/calendar'];

const args = process.argv.slice(2);
const codeArgIndex = args.findIndex((a) => a === '--code');

async function main() {
  if (codeArgIndex === -1) {
    const authUrl = oauth2Client.generateAuthUrl({ access_type: 'offline', scope: scopes, prompt: 'consent' });
    console.log('Abra esta URL no navegador e autorize:');
    console.log(authUrl);
    console.log('\nDepois, execute:');
    console.log('  node google-auth-init.js --code "<código de autorização>"');
    return;
  }

  const code = args[codeArgIndex + 1];
  if (!code) {
    console.error('Informe o código após --code');
    process.exit(1);
  }

  const { tokens } = await oauth2Client.getToken(code);
  oauth2Client.setCredentials(tokens);
  fs.writeFileSync(TOKEN_PATH, JSON.stringify(tokens, null, 2));
  console.log(`Token salvo em: ${TOKEN_PATH}`);
}

main().catch((err) => {
  console.error('Falha na obtenção do token:', err.message);
  process.exit(1);
});