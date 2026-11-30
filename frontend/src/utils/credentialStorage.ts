/**
 * Browser storage for connection secrets.
 *
 * - The non-secret connection details (uri, user, database, flags) stay in localStorage under
 *   'neo4j.connection' so the connection dialog can prefill them across visits.
 * - The Neo4j password and the AWS secret key live only in sessionStorage. They are gone when the
 *   tab closes, so the user re-enters the password in a new session.
 * - Values are base64 in storage only to keep the previous on-disk format. That is not protection.
 *
 * All access is wrapped in try/catch: storage can throw (private mode, blocked site data).
 */
import { fromBase64Utf8, toBase64Utf8 } from './base64';

export const CONNECTION_KEY = 'neo4j.connection';
export const PASSWORD_KEY = 'neo4j.connection.password';
export const AWS_SECRET_KEY = 'secretkey';
const LEGACY_PASSWORD_KEY = 'password';

const read = (storage: Storage, key: string): string | null => {
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
};

const write = (storage: Storage, key: string, value: string | null) => {
  try {
    if (value === null) {
      storage.removeItem(key);
    } else {
      storage.setItem(key, value);
    }
  } catch {
    // storage unavailable: keep working with in-memory credentials only
  }
};

// UTF-8 safe base64 (utils/base64.ts). Values written by older versions are plain btoa()
// (Latin-1); decoding falls back to that when the bytes are not valid UTF-8.
const encode = (value: string) => toBase64Utf8(value);

const decode = (value: string | null): string => {
  if (!value) {
    return '';
  }
  try {
    return fromBase64Utf8(value);
  } catch {
    return '';
  }
};

/** Saves connection details. The password (plain text) goes to sessionStorage only. */
export const saveConnection = (connection: { password?: string | null; [key: string]: unknown }) => {
  const { password, ...rest } = connection;
  write(localStorage, CONNECTION_KEY, JSON.stringify(rest));
  write(sessionStorage, PASSWORD_KEY, password ? encode(password) : null);
};

/** The Neo4j password for this browser session, or '' if the user has to re-enter it. */
export const getStoredPassword = (): string => decode(read(sessionStorage, PASSWORD_KEY));

export const clearStoredPassword = () => write(sessionStorage, PASSWORD_KEY, null);

export const saveAwsSecret = (secret: string) => write(sessionStorage, AWS_SECRET_KEY, secret ? encode(secret) : null);

export const getAwsSecret = (): string => decode(read(sessionStorage, AWS_SECRET_KEY));

/**
 * One-time migration for browsers that still hold secrets in localStorage from older versions:
 * moves them into sessionStorage and removes them from localStorage. Safe to call on every start.
 */
export const migrateLegacyCredentialStorage = () => {
  const raw = read(localStorage, CONNECTION_KEY);
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object' && 'password' in parsed) {
        const { password, ...rest } = parsed;
        if (typeof password === 'string' && password && !read(sessionStorage, PASSWORD_KEY)) {
          write(sessionStorage, PASSWORD_KEY, password); // already base64 in the old format
        }
        write(localStorage, CONNECTION_KEY, JSON.stringify(rest));
      }
    } catch {
      // unparsable entry: leave it for the existing code paths to handle
    }
  }
  const legacySecret = read(localStorage, AWS_SECRET_KEY);
  if (legacySecret !== null) {
    if (!read(sessionStorage, AWS_SECRET_KEY)) {
      write(sessionStorage, AWS_SECRET_KEY, legacySecret);
    }
    write(localStorage, AWS_SECRET_KEY, null);
  }
  write(localStorage, LEGACY_PASSWORD_KEY, null);
};
