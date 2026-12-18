import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:http/io_client.dart';

/// An error the Homedroid server (or the network) reported, worded for a person.
class ApiException implements Exception {
  ApiException(this.message, {this.status = 0, this.retryAfter});
  final String message;
  final int status;
  final int? retryAfter;
  bool get unauthorized => status == 401;
  @override
  String toString() => message;
}

/// A client for the JSON API that Homedroid's own dashboard uses (port 8800 by default).
///
/// It logs in with the dashboard password (or the view-only password) and keeps the
/// session cookie, logging in again by itself when the 24-hour session runs out.
class HomedroidApi {
  HomedroidApi({required String baseUrl, required this.password})
      : baseUrl = normalizeUrl(baseUrl) {
    final io = HttpClient()
      ..connectionTimeout = const Duration(seconds: 10)
      ..idleTimeout = const Duration(seconds: 15);
    _client = IOClient(io);
  }

  static const cookieName = 'homedroid_session';
  static const defaultPort = 8800;

  final String baseUrl;
  final String password;
  late final http.Client _client;
  String? _session;
  String role = 'admin';

  bool get isViewer => role == 'viewer';

  /// "192.168.1.105" becomes "http://192.168.1.105:8800"; full URLs are kept as typed.
  static String normalizeUrl(String input) {
    var s = input.trim();
    if (s.isEmpty) return s;
    if (!s.contains('://')) {
      final uri = Uri.tryParse('http://$s');
      final hasPort = uri != null && uri.hasPort;
      s = hasPort ? 'http://$s' : 'http://$s:$defaultPort';
    }
    while (s.endsWith('/')) {
      s = s.substring(0, s.length - 1);
    }
    return s;
  }

  /// The address the phone's modules answer on: the same host, another port.
  Uri moduleUrl(int port) {
    final u = Uri.parse(baseUrl);
    return Uri(scheme: 'http', host: u.host, port: port, path: '/');
  }

  Map<String, String> _headers({bool json = false}) => {
        'X-Homedroid-Request': '1',
        'Accept': 'application/json',
        if (json) 'Content-Type': 'application/json',
        if (_session != null) 'Cookie': '$cookieName=$_session',
      };

  Future<String> login() async {
    final res = await _send(() => _client.post(
          Uri.parse('$baseUrl/api/login'),
          headers: _headers(json: true),
          body: jsonEncode({'password': password}),
        ));
    final body = _decode(res);
    if (res.statusCode != 200) throw _error(res, body);
    final cookie = res.headers['set-cookie'] ?? '';
    final m = RegExp('$cookieName=([^;,\\s]+)').firstMatch(cookie);
    if (m == null) {
      throw ApiException('The server answered, but it did not look like Homedroid.');
    }
    _session = m.group(1);
    role = (body is Map ? body['role'] as String? : null) ?? 'admin';
    return role;
  }

  Future<void> logout() async {
    if (_session == null) return;
    try {
      await post('logout');
    } catch (_) {}
    _session = null;
  }

  void close() => _client.close();

  Future<dynamic> get(String path, {Map<String, String>? query}) =>
      _call('GET', path, query: query);
  Future<dynamic> post(String path, [Object? body]) =>
      _call('POST', path, body: body ?? const {});
  Future<dynamic> delete(String path) => _call('DELETE', path);

  Future<dynamic> _call(String method, String path,
      {Object? body, Map<String, String>? query, bool retried = false}) async {
    if (_session == null) await login();
    var uri = Uri.parse('$baseUrl/api/$path');
    if (query != null) uri = uri.replace(queryParameters: query);
    final res = await _send(() {
      switch (method) {
        case 'GET':
          return _client.get(uri, headers: _headers());
        case 'DELETE':
          return _client.delete(uri, headers: _headers());
        default:
          return _client.post(uri,
              headers: _headers(json: true), body: jsonEncode(body));
      }
    });
    if (res.statusCode == 401 && !retried) {
      _session = null;
      return _call(method, path, body: body, query: query, retried: true);
    }
    final decoded = _decode(res);
    if (res.statusCode < 200 || res.statusCode >= 300) throw _error(res, decoded);
    return decoded;
  }

  Future<http.Response> _send(Future<http.Response> Function() fn) async {
    try {
      return await fn().timeout(const Duration(seconds: 25));
    } on TimeoutException {
      throw ApiException('The phone did not answer in time.');
    } on SocketException catch (e) {
      throw ApiException('Could not reach the phone (${e.osError?.message ?? e.message}).');
    } on HandshakeException {
      throw ApiException('The secure connection failed. Check the address and https/http.');
    } on http.ClientException catch (e) {
      throw ApiException('Connection failed: ${e.message}');
    }
  }

  dynamic _decode(http.Response res) {
    final type = res.headers['content-type'] ?? '';
    if (!type.contains('json')) {
      return res.bodyBytes.isEmpty ? null : utf8.decode(res.bodyBytes, allowMalformed: true);
    }
    try {
      return jsonDecode(utf8.decode(res.bodyBytes));
    } catch (_) {
      return null;
    }
  }

  ApiException _error(http.Response res, dynamic body) {
    String msg;
    if (body is Map && body['error'] != null) {
      msg = body['error'].toString();
    } else if (res.statusCode == 404) {
      msg = 'This Homedroid version does not have that feature.';
    } else {
      msg = 'The phone answered ${res.statusCode}.';
    }
    final retry = body is Map ? (body['retryAfter'] as num?)?.toInt() : null;
    return ApiException(msg, status: res.statusCode, retryAfter: retry);
  }
}
