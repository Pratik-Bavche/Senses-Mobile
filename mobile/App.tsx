import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ActivityIndicator,
  FlatList,
  KeyboardAvoidingView,
  Platform,
  SafeAreaView,
  StatusBar,
  StyleSheet,
  Text,
  TextInput,
  TouchableOpacity,
  View,
} from 'react-native';

import {
  claimPairingCode,
  deriveMobileWsUrl,
  generateId,
  refreshSessionToken,
} from './src/api';
import {
  ChatEntry,
  ConnectionState,
  PairingSession,
  ServerFrame,
} from './src/types';

const DEFAULT_BACKEND_URL =
  process.env.EXPO_PUBLIC_BACKEND_URL?.trim() || 'http://localhost:8000';
const MAX_TEXT_LENGTH = 1000;
const CLIENT_ACK_TIMEOUT_MS = 18000;

function formatTime(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return iso;
  }
  return parsed.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export default function App() {
  const mobileIdRef = useRef<string>(generateId('mobile'));
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const pendingTimeoutsRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const reconnectAttemptRef = useRef<number>(0);
  const intentionalCloseRef = useRef<boolean>(false);

  const [backendUrlInput, setBackendUrlInput] = useState<string>(DEFAULT_BACKEND_URL);
  const [pairingCodeInput, setPairingCodeInput] = useState<string>('');
  const [isPairing, setIsPairing] = useState<boolean>(false);
  const [showPairingPanel, setShowPairingPanel] = useState<boolean>(true);

  const [session, setSession] = useState<PairingSession | null>(null);
  const [connectionState, setConnectionState] = useState<ConnectionState>('disconnected');
  const [laptopOnline, setLaptopOnline] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  const [draftText, setDraftText] = useState<string>('');
  const [messages, setMessages] = useState<ChatEntry[]>([]);
  const [isSending, setIsSending] = useState<boolean>(false);

  const clearTimers = useCallback(() => {
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    if (pingTimerRef.current) {
      clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
  }, []);

  const clearPendingMessageTimeout = useCallback((messageId: string) => {
    const timer = pendingTimeoutsRef.current.get(messageId);
    if (timer) {
      clearTimeout(timer);
      pendingTimeoutsRef.current.delete(messageId);
    }
  }, []);

  const markMessageFailed = useCallback(
    (messageId: string, reason: string) => {
      clearPendingMessageTimeout(messageId);
      setMessages((prev) =>
        prev.map((item) =>
          item.id === messageId && item.status === 'sending'
            ? { ...item, status: 'failed', errorMessage: reason }
            : item
        )
      );
      setIsSending(false);
    },
    [clearPendingMessageTimeout]
  );

  const disconnectSocket = useCallback(() => {
    intentionalCloseRef.current = true;
    clearTimers();
    if (wsRef.current) {
      wsRef.current.close();
      wsRef.current = null;
    }
    setConnectionState('disconnected');
    setLaptopOnline(false);
  }, [clearTimers]);

  const connectWebSocket = useCallback(
    async (activeSession: PairingSession, forceRefresh = false) => {
      clearTimers();
      if (wsRef.current) {
        intentionalCloseRef.current = true;
        wsRef.current.close();
        wsRef.current = null;
      }

      let sessionToUse = activeSession;
      const nowSeconds = Math.floor(Date.now() / 1000);
      if (forceRefresh || sessionToUse.tokenExpiresAt - nowSeconds < 45) {
        try {
          sessionToUse = await refreshSessionToken(sessionToUse);
          setSession(sessionToUse);
        } catch (err) {
          const msg = err instanceof Error ? err.message : 'Session expired.';
          setErrorBanner(`Session refresh failed: ${msg}. Please pair again.`);
          setConnectionState('disconnected');
          setShowPairingPanel(true);
          return;
        }
      }

      let wsUrl: string;
      try {
        wsUrl = deriveMobileWsUrl(sessionToUse.backendUrl);
      } catch (err) {
        setErrorBanner(err instanceof Error ? err.message : 'Invalid backend URL.');
        setConnectionState('disconnected');
        return;
      }

      intentionalCloseRef.current = false;
      setConnectionState('connecting');
      setErrorBanner(null);

      const ws = new WebSocket(wsUrl);
      wsRef.current = ws;

      ws.onopen = () => {
        ws.send(JSON.stringify({ type: 'auth', token: sessionToUse.accessToken }));
      };

      ws.onmessage = (event) => {
        let frame: ServerFrame;
        try {
          frame = JSON.parse(String(event.data)) as ServerFrame;
        } catch {
          setErrorBanner('Received malformed message from server.');
          return;
        }

        if (frame.type === 'authenticated') {
          reconnectAttemptRef.current = 0;
          setConnectionState('connected');
          setErrorBanner(null);
          pingTimerRef.current = setInterval(() => {
            if (ws.readyState === WebSocket.OPEN) {
              ws.send(JSON.stringify({ type: 'ping' }));
            }
          }, 25000);
          return;
        }

        if (frame.type === 'laptop_status') {
          setLaptopOnline(frame.online);
          return;
        }

        if (frame.type === 'ack') {
          clearPendingMessageTimeout(frame.message_id);
          setMessages((prev) =>
            prev.map((item) =>
              item.id === frame.message_id
                ? {
                    ...item,
                    status: 'acknowledged',
                    ackDetail: frame.detail,
                    ackTimestamp: frame.timestamp,
                  }
                : item
            )
          );
          setIsSending(false);
          return;
        }

        if (frame.type === 'error') {
          if (frame.message_id) {
            markMessageFailed(frame.message_id, frame.message);
          } else {
            setErrorBanner(`${frame.code}: ${frame.message}`);
          }
        }
      };

      ws.onerror = () => {
        setErrorBanner('WebSocket connection error. Check backend URL and network.');
      };

      ws.onclose = (closeEvent) => {
        clearTimers();
        if (wsRef.current === ws) {
          wsRef.current = null;
        }
        setConnectionState('disconnected');
        setLaptopOnline(false);

        if (intentionalCloseRef.current) {
          return;
        }

        const shouldRefresh = closeEvent.code === 4003;
        if (shouldRefresh) {
          setErrorBanner('Authentication rejected or expired. Refreshing session...');
        }

        const attempt = Math.min(reconnectAttemptRef.current, 6);
        const delayMs = Math.min(15000, 1000 * Math.pow(2, attempt));
        reconnectAttemptRef.current += 1;

        reconnectTimerRef.current = setTimeout(() => {
          connectWebSocket(sessionToUse, shouldRefresh);
        }, delayMs);
      };
    },
    [clearPendingMessageTimeout, clearTimers, markMessageFailed]
  );

  useEffect(() => {
    return () => {
      disconnectSocket();
      pendingTimeoutsRef.current.forEach((timer) => clearTimeout(timer));
      pendingTimeoutsRef.current.clear();
    };
  }, [disconnectSocket]);

  const handlePair = useCallback(async () => {
    setErrorBanner(null);
    setIsPairing(true);
    try {
      const nextSession = await claimPairingCode({
        backendUrl: backendUrlInput,
        pairingCode: pairingCodeInput,
        mobileId: mobileIdRef.current,
      });
      setSession(nextSession);
      setPairingCodeInput('');
      setShowPairingPanel(false);
      reconnectAttemptRef.current = 0;
      await connectWebSocket(nextSession);
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : 'Pairing failed.');
    } finally {
      setIsPairing(false);
    }
  }, [backendUrlInput, connectWebSocket, pairingCodeInput]);

  const handleUnpair = useCallback(() => {
    disconnectSocket();
    setSession(null);
    setShowPairingPanel(true);
    setErrorBanner(null);
  }, [disconnectSocket]);

  const handleReconnect = useCallback(() => {
    if (!session) {
      return;
    }
    reconnectAttemptRef.current = 0;
    connectWebSocket(session);
  }, [connectWebSocket, session]);

  const handleSend = useCallback(() => {
    const trimmed = draftText.trim();
    if (!trimmed) {
      setErrorBanner('Enter a message before sending.');
      return;
    }
    if (trimmed.length > MAX_TEXT_LENGTH) {
      setErrorBanner(`Message exceeds ${MAX_TEXT_LENGTH} character limit.`);
      return;
    }
    if (!session || connectionState !== 'connected' || !wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) {
      setErrorBanner('Not connected to the backend. Pair and wait for connection.');
      return;
    }

    const messageId = generateId('msg');
    const newEntry: ChatEntry = {
      id: messageId,
      text: trimmed,
      sentAt: new Date().toISOString(),
      status: 'sending',
    };

    setErrorBanner(null);
    setIsSending(true);
    setDraftText('');
    setMessages((prev) => [...prev, newEntry]);

    const timeout = setTimeout(() => {
      markMessageFailed(messageId, 'Timed out waiting for laptop acknowledgment.');
    }, CLIENT_ACK_TIMEOUT_MS);
    pendingTimeoutsRef.current.set(messageId, timeout);

    try {
      wsRef.current.send(
        JSON.stringify({
          type: 'message',
          message_id: messageId,
          text: trimmed,
        })
      );
    } catch (err) {
      markMessageFailed(
        messageId,
        err instanceof Error ? err.message : 'Failed to transmit message over WebSocket.'
      );
    }
  }, [connectionState, draftText, markMessageFailed, session]);

  const connectionLabel = useMemo(() => {
    if (!session) {
      return 'Not Paired';
    }
    if (connectionState === 'connecting') {
      return 'Connecting...';
    }
    if (connectionState === 'connected') {
      return laptopOnline ? 'Connected • Laptop Online' : 'Connected • Laptop Offline';
    }
    return 'Disconnected';
  }, [connectionState, laptopOnline, session]);

  const statusColor = useMemo(() => {
    if (!session || connectionState === 'disconnected') {
      return '#ef4444';
    }
    if (connectionState === 'connecting') {
      return '#f59e0b';
    }
    return laptopOnline ? '#10b981' : '#f59e0b';
  }, [connectionState, laptopOnline, session]);

  const canSend =
    Boolean(session) &&
    connectionState === 'connected' &&
    draftText.trim().length > 0 &&
    !isSending;

  return (
    <SafeAreaView style={styles.safeArea}>
      <StatusBar barStyle="light-content" />
      <KeyboardAvoidingView
        style={styles.container}
        behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      >
        {/* Header */}
        <View style={styles.header}>
          <View style={styles.headerTopRow}>
            <View>
              <Text style={styles.title}>SENSES AI</Text>
              <Text style={styles.subtitle}>Connectivity Demo • Text & Ack Only</Text>
            </View>
            <TouchableOpacity
              style={styles.headerButton}
              onPress={() => setShowPairingPanel((v) => !v)}
            >
              <Text style={styles.headerButtonText}>
                {showPairingPanel ? 'Hide Setup' : session ? 'Device' : 'Pair'}
              </Text>
            </TouchableOpacity>
          </View>

          <View style={styles.statusRow}>
            <View style={[styles.statusDot, { backgroundColor: statusColor }]} />
            <Text style={styles.statusText}>{connectionLabel}</Text>
            {connectionState === 'connecting' && (
              <ActivityIndicator size="small" color="#f59e0b" style={styles.statusSpinner} />
            )}
          </View>
        </View>

        {/* Pairing / Connection Panel */}
        {showPairingPanel && (
          <View style={styles.card}>
            {!session ? (
              <>
                <Text style={styles.cardTitle}>Pair with Laptop Agent</Text>
                <Text style={styles.label}>Backend URL</Text>
                <TextInput
                  style={styles.input}
                  value={backendUrlInput}
                  onChangeText={setBackendUrlInput}
                  placeholder="https://your-backend-host"
                  placeholderTextColor="#64748b"
                  autoCapitalize="none"
                  autoCorrect={false}
                  keyboardType="url"
                />

                <Text style={styles.label}>Single-Use Pairing Code (from laptop terminal)</Text>
                <TextInput
                  style={styles.input}
                  value={pairingCodeInput}
                  onChangeText={setPairingCodeInput}
                  placeholder="e.g. A7K9M2"
                  placeholderTextColor="#64748b"
                  autoCapitalize="characters"
                  autoCorrect={false}
                  maxLength={12}
                />

                <TouchableOpacity
                  style={[styles.primaryButton, isPairing && styles.buttonDisabled]}
                  onPress={handlePair}
                  disabled={isPairing}
                >
                  {isPairing ? (
                    <ActivityIndicator color="#ffffff" />
                  ) : (
                    <Text style={styles.primaryButtonText}>Pair Device</Text>
                  )}
                </TouchableOpacity>
              </>
            ) : (
              <>
                <Text style={styles.cardTitle}>Paired Laptop</Text>
                <Text style={styles.metaText}>Laptop: {session.laptopName}</Text>
                <Text style={styles.metaText} numberOfLines={1}>
                  Backend: {session.backendUrl}
                </Text>
                <View style={styles.actionRow}>
                  <TouchableOpacity style={styles.secondaryButton} onPress={handleReconnect}>
                    <Text style={styles.secondaryButtonText}>Reconnect</Text>
                  </TouchableOpacity>
                  <TouchableOpacity style={styles.dangerButton} onPress={handleUnpair}>
                    <Text style={styles.dangerButtonText}>Unpair</Text>
                  </TouchableOpacity>
                </View>
              </>
            )}
          </View>
        )}

        {/* Error Banner */}
        {errorBanner && (
          <View style={styles.errorBanner}>
            <Text style={styles.errorText}>{errorBanner}</Text>
            <TouchableOpacity onPress={() => setErrorBanner(null)}>
              <Text style={styles.dismissText}>Dismiss</Text>
            </TouchableOpacity>
          </View>
        )}

        {/* Message History */}
        <FlatList
          style={styles.list}
          contentContainerStyle={messages.length === 0 ? styles.emptyListContent : styles.listContent}
          data={messages}
          keyExtractor={(item) => item.id}
          ListEmptyComponent={
            <View style={styles.emptyState}>
              <Text style={styles.emptyTitle}>No messages yet</Text>
              <Text style={styles.emptyBody}>
                Pair with your running laptop agent and send a text message below. This prototype
                only forwards text and displays the laptop acknowledgment.
              </Text>
            </View>
          }
          renderItem={({ item }) => (
            <View style={styles.messageGroup}>
              <View style={styles.sentBubble}>
                <Text style={styles.sentText}>{item.text}</Text>
                <View style={styles.bubbleFooter}>
                  <Text style={styles.timestampText}>{formatTime(item.sentAt)}</Text>
                  {item.status === 'sending' && (
                    <View style={styles.inlineStatus}>
                      <ActivityIndicator size="small" color="#93c5fd" />
                      <Text style={styles.sendingLabel}>Sending...</Text>
                    </View>
                  )}
                  {item.status === 'acknowledged' && (
                    <Text style={styles.ackBadge}>Acknowledged</Text>
                  )}
                  {item.status === 'failed' && <Text style={styles.failedBadge}>Failed</Text>}
                </View>
              </View>

              {item.status === 'acknowledged' && item.ackDetail && (
                <View style={styles.ackBubble}>
                  <Text style={styles.ackHeader}>Laptop Acknowledgment</Text>
                  <Text style={styles.ackBody}>{item.ackDetail}</Text>
                  {item.ackTimestamp && (
                    <Text style={styles.timestampText}>{formatTime(item.ackTimestamp)}</Text>
                  )}
                </View>
              )}

              {item.status === 'failed' && item.errorMessage && (
                <View style={styles.failedBubble}>
                  <Text style={styles.failedBody}>{item.errorMessage}</Text>
                </View>
              )}
            </View>
          )}
        />

        {/* Message Composer */}
        <View style={styles.composer}>
          <TextInput
            style={styles.composerInput}
            value={draftText}
            onChangeText={setDraftText}
            placeholder={
              session
                ? laptopOnline
                  ? 'Type a message to send to your laptop...'
                  : 'Laptop is offline (sending will show unavailable error)'
                : 'Pair your device above to send messages'
            }
            placeholderTextColor="#64748b"
            multiline
            maxLength={MAX_TEXT_LENGTH}
            editable={Boolean(session)}
          />
          <TouchableOpacity
            style={[styles.sendButton, !canSend && styles.buttonDisabled]}
            onPress={handleSend}
            disabled={!canSend}
          >
            {isSending ? (
              <ActivityIndicator size="small" color="#ffffff" />
            ) : (
              <Text style={styles.sendButtonText}>Send</Text>
            )}
          </TouchableOpacity>
        </View>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safeArea: {
    flex: 1,
    backgroundColor: '#0b1220',
    paddingTop: Platform.OS === 'android' ? StatusBar.currentHeight ?? 0 : 0,
  },
  container: {
    flex: 1,
    backgroundColor: '#0b1220',
  },
  header: {
    paddingHorizontal: 16,
    paddingVertical: 14,
    borderBottomWidth: 1,
    borderBottomColor: '#1e293b',
    backgroundColor: '#0f172a',
  },
  headerTopRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
  },
  title: {
    fontSize: 22,
    fontWeight: '700',
    color: '#f8fafc',
    letterSpacing: 0.6,
  },
  subtitle: {
    fontSize: 12,
    color: '#94a3b8',
    marginTop: 2,
  },
  headerButton: {
    paddingHorizontal: 12,
    paddingVertical: 6,
    borderRadius: 8,
    backgroundColor: '#1e293b',
    borderWidth: 1,
    borderColor: '#334155',
  },
  headerButtonText: {
    color: '#e2e8f0',
    fontSize: 13,
    fontWeight: '600',
  },
  statusRow: {
    flexDirection: 'row',
    alignItems: 'center',
    marginTop: 10,
  },
  statusDot: {
    width: 9,
    height: 9,
    borderRadius: 5,
    marginRight: 8,
  },
  statusText: {
    color: '#cbd5e1',
    fontSize: 13,
    fontWeight: '500',
  },
  statusSpinner: {
    marginLeft: 8,
  },
  card: {
    margin: 12,
    padding: 14,
    borderRadius: 12,
    backgroundColor: '#111827',
    borderWidth: 1,
    borderColor: '#1f2937',
  },
  cardTitle: {
    fontSize: 15,
    fontWeight: '700',
    color: '#f1f5f9',
    marginBottom: 10,
  },
  label: {
    fontSize: 12,
    color: '#94a3b8',
    marginBottom: 4,
    marginTop: 6,
  },
  input: {
    backgroundColor: '#0b1220',
    borderWidth: 1,
    borderColor: '#334155',
    borderRadius: 8,
    paddingHorizontal: 12,
    paddingVertical: 10,
    color: '#f8fafc',
    fontSize: 14,
    marginBottom: 6,
  },
  primaryButton: {
    backgroundColor: '#2563eb',
    borderRadius: 8,
    paddingVertical: 12,
    alignItems: 'center',
    marginTop: 8,
  },
  primaryButtonText: {
    color: '#ffffff',
    fontSize: 15,
    fontWeight: '600',
  },
  metaText: {
    color: '#cbd5e1',
    fontSize: 13,
    marginBottom: 4,
  },
  actionRow: {
    flexDirection: 'row',
    gap: 10,
    marginTop: 10,
  },
  secondaryButton: {
    flex: 1,
    backgroundColor: '#1e293b',
    borderRadius: 8,
    paddingVertical: 10,
    alignItems: 'center',
  },
  secondaryButtonText: {
    color: '#e2e8f0',
    fontWeight: '600',
  },
  dangerButton: {
    flex: 1,
    backgroundColor: '#7f1d1d',
    borderRadius: 8,
    paddingVertical: 10,
    alignItems: 'center',
  },
  dangerButtonText: {
    color: '#fecaca',
    fontWeight: '600',
  },
  errorBanner: {
    marginHorizontal: 12,
    marginTop: 8,
    padding: 12,
    borderRadius: 10,
    backgroundColor: '#450a0a',
    borderWidth: 1,
    borderColor: '#b91c1c',
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 10,
  },
  errorText: {
    color: '#fecaca',
    fontSize: 13,
    flex: 1,
  },
  dismissText: {
    color: '#fca5a5',
    fontSize: 12,
    fontWeight: '700',
  },
  list: {
    flex: 1,
  },
  listContent: {
    padding: 12,
    gap: 12,
  },
  emptyListContent: {
    flexGrow: 1,
    justifyContent: 'center',
    padding: 24,
  },
  emptyState: {
    alignItems: 'center',
  },
  emptyTitle: {
    color: '#cbd5e1',
    fontSize: 16,
    fontWeight: '600',
    marginBottom: 6,
  },
  emptyBody: {
    color: '#64748b',
    fontSize: 13,
    textAlign: 'center',
    lineHeight: 19,
  },
  messageGroup: {
    gap: 6,
  },
  sentBubble: {
    alignSelf: 'flex-end',
    maxWidth: '86%',
    backgroundColor: '#1d4ed8',
    borderRadius: 12,
    paddingHorizontal: 14,
    paddingVertical: 10,
  },
  sentText: {
    color: '#ffffff',
    fontSize: 15,
    lineHeight: 20,
  },
  bubbleFooter: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    marginTop: 6,
    gap: 10,
  },
  timestampText: {
    color: '#94a3b8',
    fontSize: 11,
  },
  inlineStatus: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4,
  },
  sendingLabel: {
    color: '#bfdbfe',
    fontSize: 11,
  },
  ackBadge: {
    color: '#86efac',
    fontSize: 11,
    fontWeight: '700',
  },
  failedBadge: {
    color: '#fca5a5',
    fontSize: 11,
    fontWeight: '700',
  },
  ackBubble: {
    alignSelf: 'flex-start',
    maxWidth: '86%',
    backgroundColor: '#0f291e',
    borderWidth: 1,
    borderColor: '#166534',
    borderRadius: 12,
    paddingHorizontal: 14,
    paddingVertical: 10,
  },
  ackHeader: {
    color: '#86efac',
    fontSize: 11,
    fontWeight: '700',
    marginBottom: 3,
  },
  ackBody: {
    color: '#dcfce7',
    fontSize: 14,
    lineHeight: 19,
    marginBottom: 4,
  },
  failedBubble: {
    alignSelf: 'flex-end',
    maxWidth: '86%',
    backgroundColor: '#3b0a0a',
    borderWidth: 1,
    borderColor: '#991b1b',
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 8,
  },
  failedBody: {
    color: '#fecaca',
    fontSize: 12,
  },
  composer: {
    flexDirection: 'row',
    alignItems: 'flex-end',
    padding: 12,
    gap: 10,
    borderTopWidth: 1,
    borderTopColor: '#1e293b',
    backgroundColor: '#0f172a',
  },
  composerInput: {
    flex: 1,
    minHeight: 44,
    maxHeight: 110,
    backgroundColor: '#0b1220',
    borderWidth: 1,
    borderColor: '#334155',
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 10,
    color: '#f8fafc',
    fontSize: 14,
  },
  sendButton: {
    backgroundColor: '#2563eb',
    borderRadius: 10,
    paddingHorizontal: 18,
    height: 44,
    justifyContent: 'center',
    alignItems: 'center',
  },
  sendButtonText: {
    color: '#ffffff',
    fontSize: 15,
    fontWeight: '700',
  },
  buttonDisabled: {
    opacity: 0.45,
  },
});
