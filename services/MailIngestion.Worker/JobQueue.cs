using System.Security.Cryptography;
using System.Text.RegularExpressions;
using Microsoft.Data.Sqlite;

namespace Procurement.MailIngestion;

public sealed record Job(string Id, byte[] Payload, int Attempt, string LeaseToken);

public sealed class QueueCapacityException : Exception
{
    public string Code => "QUEUE_CAPACITY_EXCEEDED";
    public QueueCapacityException() : base("QUEUE_CAPACITY_EXCEEDED") { }
}

/// <summary>
/// A separate, private ingestion database. It never owns procurement business tables.
/// Immediate transactions serialize quota checks and leasing across worker processes.
/// </summary>
public sealed class JobQueue
{
    public const int DatabaseApplicationId = 0x504D4951; // PMIQ; not the website database.
    public const int DatabaseSchemaVersion = 1;
    private readonly QueueOptions options;
    private static readonly string[] Columns =
    ["id", "payload", "payload_bytes", "status", "attempt", "available_at", "lease_token", "lease_until", "last_error", "created_at", "updated_at"];
    private static readonly Regex SafeCode = new("^[A-Z][A-Z0-9_]{0,79}$", RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);

    public JobQueue(QueueOptions options)
    {
        this.options = options;
        if (!Path.IsPathFullyQualified(options.DatabasePath) || options.MaxPendingJobs < 1 ||
            options.MaxPendingBytes < 1 || options.MaxRetainedJobs < 1 || options.MaxAttempts < 1)
            throw new ArgumentException("INVALID_QUEUE_CONFIGURATION");
    }

    public void Initialize()
    {
        var created = false;
        if (File.Exists(options.DatabasePath))
        {
            // Check in read-only mode BEFORE journal-mode changes. An operator pointing
            // this worker at the website DB must not cause even a PRAGMA mutation.
            ValidateExistingDatabase();
        }
        else
        {
            var fileOptions = new FileStreamOptions { Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None };
            if (!OperatingSystem.IsWindows()) fileOptions.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
            try
            {
                using var file = new FileStream(options.DatabasePath, fileOptions);
                created = true;
            }
            catch (IOException) when (File.Exists(options.DatabasePath))
            {
                // Another initializer may have won. Only a completely initialized,
                // marked database is accepted; incomplete/unrelated files fail closed.
                ValidateExistingDatabase();
            }
        }

        using var connection = Open();
        Execute(connection, null, "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;");
        if (!created) return;
        using var transaction = connection.BeginTransaction(deferred: false);
        Execute(connection, transaction, """
            CREATE TABLE ingestion_jobs (
                id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=64),
                payload BLOB,
                payload_bytes INTEGER NOT NULL CHECK(payload_bytes>=0),
                status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed')),
                attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt>=0),
                available_at INTEGER NOT NULL,
                lease_token TEXT,
                lease_until INTEGER,
                last_error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                CHECK((status='succeeded' AND payload IS NULL AND payload_bytes=0) OR
                      (status!='succeeded' AND payload IS NOT NULL AND length(payload)=payload_bytes)),
                CHECK((status='running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR
                      (status!='running' AND lease_token IS NULL AND lease_until IS NULL))
            );
            CREATE INDEX ingestion_jobs_ready ON ingestion_jobs(status,available_at,lease_until);
            """);
        Execute(connection, transaction, $"PRAGMA application_id={DatabaseApplicationId}; PRAGMA user_version={DatabaseSchemaVersion};");
        transaction.Commit();
    }

    public bool Enqueue(byte[] payload, DateTimeOffset now)
    {
        ArgumentNullException.ThrowIfNull(payload);
        if (payload.Length > BatchValidator.MaxInputBytes) throw new BatchValidationException("BATCH_LIMIT");
        // Snapshot before computing the receipt, so caller mutations cannot make the
        // stored payload disagree with the deduplication hash.
        var snapshot = payload.ToArray();
        var id = Convert.ToHexStringLower(SHA256.HashData(snapshot));
        using var connection = Open();
        using var transaction = connection.BeginTransaction(deferred: false);
        if (Scalar(connection, transaction, "SELECT COUNT(*) FROM ingestion_jobs WHERE id=$id", ("$id", id)) != 0)
        {
            transaction.Commit();
            return false;
        }
        var retained = Scalar(connection, transaction, "SELECT COUNT(*) FROM ingestion_jobs");
        var pending = Scalar(connection, transaction, "SELECT COUNT(*) FROM ingestion_jobs WHERE payload IS NOT NULL");
        var bytes = Scalar(connection, transaction, "SELECT COALESCE(SUM(payload_bytes),0) FROM ingestion_jobs");
        // Failed jobs retain their payload for investigation and MUST count against
        // both limits. Receipts are bounded too, and never silently evicted/replayed.
        if (retained >= options.MaxRetainedJobs || pending >= options.MaxPendingJobs ||
            snapshot.LongLength > options.MaxPendingBytes - bytes)
            throw new QueueCapacityException();
        var timestamp = now.ToUnixTimeMilliseconds();
        Execute(connection, transaction, """
            INSERT INTO ingestion_jobs(id,payload,payload_bytes,status,attempt,available_at,created_at,updated_at)
            VALUES($id,$payload,$bytes,'pending',0,$now,$now,$now)
            """, ("$id", id), ("$payload", snapshot), ("$bytes", snapshot.Length), ("$now", timestamp));
        transaction.Commit();
        return true;
    }

    public Job? Claim(DateTimeOffset now, TimeSpan lease)
    {
        if (lease <= TimeSpan.Zero) throw new ArgumentOutOfRangeException(nameof(lease));
        var timestamp = now.ToUnixTimeMilliseconds();
        var expiry = now.Add(lease).ToUnixTimeMilliseconds();
        using var connection = Open();
        using var transaction = connection.BeginTransaction(deferred: false);
        // A crashed process never calls Fail. Count claims, not reported failures,
        // so repeated crashes cannot bypass the finite attempt budget.
        Execute(connection, transaction, """
            UPDATE ingestion_jobs SET status='failed',last_error='LEASE_ATTEMPTS_EXHAUSTED',
                lease_token=NULL,lease_until=NULL,updated_at=$now
            WHERE status='running' AND lease_until<=$now AND attempt>=$max
            """, ("$now", timestamp), ("$max", options.MaxAttempts));
        Execute(connection, transaction, """
            UPDATE ingestion_jobs SET status='failed',last_error='RETRY_ATTEMPTS_EXHAUSTED',updated_at=$now
            WHERE status='pending' AND attempt>=$max
            """, ("$now", timestamp), ("$max", options.MaxAttempts));
        string? id = null;
        byte[]? payload = null;
        var attempt = 0;
        using (var command = Command(connection, transaction, """
            SELECT id,payload,attempt FROM ingestion_jobs
            WHERE attempt<$max AND ((status='pending' AND available_at<=$now)
                OR (status='running' AND lease_until<=$now))
            ORDER BY available_at,created_at,id LIMIT 1
            """, ("$max", options.MaxAttempts), ("$now", timestamp)))
        using (var reader = command.ExecuteReader())
        {
            if (reader.Read())
            {
                id = reader.GetString(0);
                payload = (byte[])reader[1];
                attempt = checked(reader.GetInt32(2) + 1);
            }
        }
        if (id is null)
        {
            transaction.Commit();
            return null;
        }
        var token = Guid.NewGuid().ToString("N");
        Execute(connection, transaction, """
            UPDATE ingestion_jobs SET status='running',attempt=$attempt,lease_token=$token,
                lease_until=$expiry,updated_at=$now WHERE id=$id
            """, ("$attempt", attempt), ("$token", token), ("$expiry", expiry), ("$now", timestamp), ("$id", id));
        transaction.Commit();
        return new Job(id, payload!, attempt, token);
    }

    public bool Complete(Job job, DateTimeOffset now)
    {
        using var connection = Open();
        // The token AND unexpired lease fence stale workers after crash recovery.
        return Execute(connection, null, """
            UPDATE ingestion_jobs SET status='succeeded',payload=NULL,payload_bytes=0,
                lease_token=NULL,lease_until=NULL,last_error=NULL,updated_at=$now
            WHERE id=$id AND status='running' AND lease_token=$token AND lease_until>$now
            """, ("$id", job.Id), ("$token", job.LeaseToken), ("$now", now.ToUnixTimeMilliseconds())) == 1;
    }

    public bool Fail(Job job, string safeCode, bool retryable, DateTimeOffset now, int maxAttempts, TimeSpan retryDelay)
    {
        if (maxAttempts < 1 || retryDelay < TimeSpan.Zero) throw new ArgumentException("INVALID_RETRY_POLICY");
        var code = SafeCode.IsMatch(safeCode ?? "") ? safeCode : "IMPORT_FAILED";
        var retry = retryable && job.Attempt < Math.Min(maxAttempts, options.MaxAttempts);
        using var connection = Open();
        return Execute(connection, null, """
            UPDATE ingestion_jobs SET status=$status,available_at=$available,lease_token=NULL,
                lease_until=NULL,last_error=$code,updated_at=$now
            WHERE id=$id AND status='running' AND lease_token=$token AND lease_until>$now
            """, ("$status", retry ? "pending" : "failed"), ("$available", now.Add(retryDelay).ToUnixTimeMilliseconds()),
            ("$code", code!), ("$now", now.ToUnixTimeMilliseconds()), ("$id", job.Id), ("$token", job.LeaseToken)) == 1;
    }

    public IReadOnlyDictionary<string, long> Stats()
    {
        ValidateExistingDatabase();
        var result = new Dictionary<string, long>(StringComparer.Ordinal)
        { ["pending"] = 0, ["running"] = 0, ["succeeded"] = 0, ["failed"] = 0, ["total"] = 0, ["retained_bytes"] = 0 };
        using var connection = Open(readOnly: true);
        using var command = Command(connection, null, "SELECT status,COUNT(*),COALESCE(SUM(payload_bytes),0) FROM ingestion_jobs GROUP BY status");
        using var reader = command.ExecuteReader();
        while (reader.Read())
        {
            result[reader.GetString(0)] = reader.GetInt64(1);
            result["total"] += reader.GetInt64(1);
            result["retained_bytes"] += reader.GetInt64(2);
        }
        return result;
    }

    public IReadOnlyDictionary<string, long> FailureCounts()
    {
        ValidateExistingDatabase();
        var result = new Dictionary<string, long>(StringComparer.Ordinal);
        using var connection = Open(readOnly: true);
        using var command = Command(connection, null, "SELECT last_error,COUNT(*) FROM ingestion_jobs WHERE status='failed' GROUP BY last_error");
        using var reader = command.ExecuteReader();
        while (reader.Read())
        {
            var code = reader.IsDBNull(0) ? "IMPORT_FAILED" : reader.GetString(0);
            if (!SafeCode.IsMatch(code)) code = "IMPORT_FAILED";
            result[code] = result.GetValueOrDefault(code) + reader.GetInt64(1);
        }
        return result;
    }

    private void ValidateExistingDatabase()
    {
        if (new FileInfo(options.DatabasePath).Length == 0) throw new InvalidOperationException("QUEUE_DATABASE_SCHEMA_MISMATCH");
        using var connection = Open(readOnly: true);
        if (Scalar(connection, null, "PRAGMA application_id") != DatabaseApplicationId ||
            Scalar(connection, null, "PRAGMA user_version") != DatabaseSchemaVersion ||
            Scalar(connection, null, "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'") != 1 ||
            Scalar(connection, null, "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='ingestion_jobs'") != 1)
            throw new InvalidOperationException("QUEUE_DATABASE_SCHEMA_MISMATCH");
        using var command = Command(connection, null, "PRAGMA table_info(ingestion_jobs)");
        using var reader = command.ExecuteReader();
        var actual = new List<string>();
        while (reader.Read()) actual.Add(reader.GetString(1));
        if (!actual.SequenceEqual(Columns)) throw new InvalidOperationException("QUEUE_DATABASE_SCHEMA_MISMATCH");
    }

    private SqliteConnection Open(bool readOnly = false)
    {
        var connection = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = options.DatabasePath,
            Mode = readOnly ? SqliteOpenMode.ReadOnly : SqliteOpenMode.ReadWrite,
            Pooling = false,
            DefaultTimeout = 5
        }.ToString());
        try
        {
            connection.Open();
            Execute(connection, null, "PRAGMA trusted_schema=OFF; PRAGMA busy_timeout=5000;");
            return connection;
        }
        catch { connection.Dispose(); throw; }
    }

    private static SqliteCommand Command(SqliteConnection connection, SqliteTransaction? transaction, string sql,
        params (string Name, object Value)[] parameters)
    {
        var command = connection.CreateCommand();
        command.CommandText = sql;
        command.Transaction = transaction;
        foreach (var (name, value) in parameters) command.Parameters.AddWithValue(name, value);
        return command;
    }

    private static int Execute(SqliteConnection connection, SqliteTransaction? transaction, string sql,
        params (string Name, object Value)[] parameters)
    {
        using var command = Command(connection, transaction, sql, parameters);
        return command.ExecuteNonQuery();
    }

    private static long Scalar(SqliteConnection connection, SqliteTransaction? transaction, string sql,
        params (string Name, object Value)[] parameters)
    {
        using var command = Command(connection, transaction, sql, parameters);
        return Convert.ToInt64(command.ExecuteScalar(), System.Globalization.CultureInfo.InvariantCulture);
    }
}
