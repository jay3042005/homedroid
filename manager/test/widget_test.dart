import 'package:flutter_test/flutter_test.dart';
import 'package:homedroid_manager/api.dart';

void main() {
  test('adds http and the dashboard port to a bare address', () {
    expect(HomedroidApi.normalizeUrl('192.168.1.105'), 'http://192.168.1.105:8800');
    expect(HomedroidApi.normalizeUrl('https://hd.example.com/'), 'https://hd.example.com');
    expect(HomedroidApi.normalizeUrl('10.0.0.2:9000'), 'http://10.0.0.2:9000');
  });
}
