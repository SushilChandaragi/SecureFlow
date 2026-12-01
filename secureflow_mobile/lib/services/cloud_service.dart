/// SecureFlow Mobile — CloudService
///
/// Dart port of cloud_manager.py — Azure Blob Storage operations using
/// container-scoped SAS token authentication over HTTPS.
/// All downloads are kept in RAM (Uint8List) and never touch disk.
library;

import 'dart:io';
import 'dart:typed_data';
import 'package:http/http.dart' as http;

class CloudServiceException implements Exception {
  final String message;
  const CloudServiceException(this.message);
  @override
  String toString() => 'CloudServiceException: $message';
}

class CloudObjectInfo {
  final String key;
  final int sizeBytes;
  final DateTime? lastModified;

  const CloudObjectInfo({
    required this.key,
    required this.sizeBytes,
    required this.lastModified,
  });
}

class CloudService {
  final String accountName;
  final String containerName;
  final String _sasToken;

  CloudService({
    required this.accountName,
    required this.containerName,
    required String sasToken,
  }) : _sasToken = sasToken.trim().replaceFirst(RegExp(r'^\?'), '');

  String get _baseUrl =>
      'https://$accountName.blob.core.windows.net/$containerName';

  Uri _blobUri(String objectKey) {
    final encoded = Uri.encodeComponent(objectKey);
    return Uri.parse('$_baseUrl/$encoded?$_sasToken');
  }

  Uri _listUri({String? marker}) {
    final buffer = StringBuffer('$_baseUrl?restype=container&comp=list&$_sasToken');
    if (marker != null && marker.isNotEmpty) {
      buffer.write('&marker=${Uri.encodeQueryComponent(marker)}');
    }
    return Uri.parse(buffer.toString());
  }

  String _sanitizeKey(String rawKey) {
    return rawKey.replaceAll(RegExp(r'[^A-Za-z0-9._-]'), '_');
  }

  DateTime? _parseAzureDate(String? raw) {
    if (raw == null || raw.isEmpty) return null;
    try {
      return HttpDate.parse(raw);
    } catch (_) {
      return DateTime.tryParse(raw);
    }
  }

  // ── Inventory ──────────────────────────────────────────────────────────────

  /// List all .enc blobs in the Azure container with size and modified time.
  Future<List<CloudObjectInfo>> getVaultInventory() async {
    final List<CloudObjectInfo> objects = [];
    String? marker;

    do {
      final response = await http.get(_listUri(marker: marker));

      if (response.statusCode != 200) {
        throw CloudServiceException(
          'Azure list failed: ${response.statusCode} ${response.body}',
        );
      }

      final body = response.body;
      final blobMatches =
          RegExp(r'<Blob>(.*?)</Blob>', dotAll: true).allMatches(body);
      for (final m in blobMatches) {
        final block = m.group(1) ?? '';
        final key =
            RegExp(r'<Name>([^<]+)</Name>').firstMatch(block)?.group(1) ?? '';
        if (key.isEmpty || !key.toLowerCase().endsWith('.enc')) continue;

        final sizeRaw = RegExp(r'<Content-Length>(\d+)</Content-Length>')
            .firstMatch(block)
            ?.group(1);
        final size = int.tryParse(sizeRaw ?? '') ?? 0;
        final lastRaw = RegExp(r'<Last-Modified>([^<]+)</Last-Modified>')
            .firstMatch(block)
            ?.group(1);
        final lastModified = _parseAzureDate(lastRaw);

        objects.add(CloudObjectInfo(
          key: key,
          sizeBytes: size,
          lastModified: lastModified,
        ));
      }

      final nextMatch =
          RegExp(r'<NextMarker>([^<]+)</NextMarker>').firstMatch(body);
      final next = nextMatch?.group(1)?.trim();
      marker = (next != null && next.isNotEmpty) ? next : null;
    } while (marker != null);

    objects.sort((a, b) => a.key.compareTo(b.key));
    return objects;
  }

  // ── Download ───────────────────────────────────────────────────────────────

  /// Download a blob to a RAM buffer — never writes to disk.
  Future<Uint8List> downloadToBuffer(String objectKey) async {
    final response = await http.get(_blobUri(objectKey));

    if (response.statusCode != 200) {
      throw CloudServiceException(
        'Azure download failed: ${response.statusCode} ${response.body}',
      );
    }
    return response.bodyBytes;
  }

  // ── Upload ─────────────────────────────────────────────────────────────────

  /// Upload encrypted bytes to Azure Blob Storage.
  Future<void> uploadVaultFile(Uint8List data, String objectKey) async {
    final safeKey = _sanitizeKey(objectKey);
    final response = await http.put(
      _blobUri(safeKey),
      headers: const {
        'x-ms-blob-type': 'BlockBlob',
        'Content-Type': 'application/octet-stream',
      },
      body: data,
    );

    if (response.statusCode != 201 && response.statusCode != 200) {
      throw CloudServiceException(
        'Azure upload failed: ${response.statusCode} ${response.body}',
      );
    }
  }

  // ── Delete ─────────────────────────────────────────────────────────────────

  /// Cryptographic shred — delete a blob from Azure Blob Storage.
  Future<void> deleteVaultFile(String objectKey) async {
    final response = await http.delete(_blobUri(objectKey));

    if (response.statusCode != 202 &&
        response.statusCode != 204 &&
        response.statusCode != 200) {
      throw CloudServiceException(
        'Azure delete failed: ${response.statusCode} ${response.body}',
      );
    }
  }
}
