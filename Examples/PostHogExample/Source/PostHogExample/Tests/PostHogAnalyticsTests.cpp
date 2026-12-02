#if WITH_DEV_AUTOMATION_TESTS
#include "PostHogAnalyticsProvider.h"
#include "PostHogSubsystem.h"
#include "Analytics.h"
#include "Engine/Engine.h"
#include "Engine/GameInstance.h"
#include "Engine/World.h"
#include "HAL/FileManager.h"
#include "Misc/AutomationTest.h"
#include "Misc/Paths.h"
#include "Misc/ScopeLock.h"
#include "Modules/ModuleManager.h"
#include "UObject/StrongObjectPtr.h"

namespace
{
class FAnalyticsLatent final : public IAutomationLatentCommand
{
public:
    FAnalyticsLatent(FAutomationTestBase* InTest, EPostHogSessionMode InSessionMode)
        : Test(InTest), SessionMode(InSessionMode)
    {
        auto* Settings = GetMutableDefault<UPostHogSettings>();
        bPrevAuto = Settings->bAutoInitialize;
        Settings->bAutoInitialize = false;
        Root = FPaths::ProjectSavedDir() / TEXT("PostHogAnalyticsTests") / FGuid::NewGuid().ToString();
        Deadline = FPlatformTime::Seconds() + 15.0;
    }

    ~FAnalyticsLatent()
    {
        if (Instance.IsValid())
        {
            Instance->Shutdown();
            if (GEngine) { GEngine->DestroyWorldContext(Instance->GetWorld()); }
            Instance.Reset();
        }
        GetMutableDefault<UPostHogSettings>()->bAutoInitialize = bPrevAuto;
        IFileManager::Get().DeleteDirectory(*Root, false, true);
    }

    bool Update() override
    {
        if (FPlatformTime::Seconds() > Deadline)
        {
            Test->AddError(TEXT("Analytics test timed out"));
            return true;
        }
        if (Phase == 0)
        {
            Instance.Reset(NewObject<UGameInstance>(GEngine));
            FWorldContext& Context = GEngine->CreateNewWorldContext(EWorldType::Game);
            Context.OwningGameInstance = Instance.Get();
            UWorld* World = UWorld::CreateWorld(EWorldType::Game, false);
            Context.SetCurrentWorld(World);
            Instance->Init();

            auto* Subsystem = Instance->GetSubsystem<UPostHogSubsystem>();
            Test->TestFalse(TEXT("uninitialized cannot bind"), Subsystem->BindAnalyticsProvider());

            FPostHogConfig Config;
            Config.ProjectToken = TEXT("phc_test_analytics");
            Config.Host = TEXT("http://127.0.0.1:9");
            Config.StorageRoot = Root;
            Config.SessionMode = SessionMode;
            Config.bPreloadFeatureFlags = false;
            Config.bCaptureApplicationLifecycleEvents = false;
            Config.ShutdownTimeoutMilliseconds = 500;
            auto Seen = Events;
            Config.BeforeSend = [Seen](FJsonObject& Event)
            {
                FString Name;
                Event.TryGetStringField(TEXT("event"), Name);
                FString SessionId;
                const TSharedPtr<FJsonObject>* Props = nullptr;
                if (Event.TryGetObjectField(TEXT("properties"), Props) && Props && Props->IsValid())
                {
                    (*Props)->TryGetStringField(TEXT("$session_id"), SessionId);
                }
                FScopeLock Lock(&Seen->Mutex);
                Seen->Entries.Emplace(MoveTemp(Name), MoveTemp(SessionId));
                return true;
            };
            Test->TestTrue(TEXT("setup started"), Subsystem->SetupWithConfig(MoveTemp(Config), true, true));
            Phase = 1;
            return false;
        }
        auto* Subsystem = Instance->GetSubsystem<UPostHogSubsystem>();
        if (Phase == 1)
        {
            if (Subsystem->GetState() == EPostHogSubsystemState::Initializing) { return false; }
            Test->TestEqual(TEXT("ready"), Subsystem->GetState(), EPostHogSubsystemState::Ready);
            Test->TestTrue(TEXT("bind analytics provider"), Subsystem->BindAnalyticsProvider());

            auto Provider = FPostHogAnalyticsProvider::GetBoundProvider();
            auto Client = Subsystem->GetClient();
            Test->TestTrue(TEXT("bound provider resolved"), Provider.IsValid());
            Test->TestTrue(TEXT("client resolved"), Client.IsValid());
            if (Provider && Client)
            {
                Test->TestFalse(TEXT("SetSessionID unsupported"), Provider->SetSessionID(TEXT("custom")));
                Test->TestFalse(TEXT("session inactive before StartSession"), Client->IsSessionActive());

                // Ending when no session is active must neither emit SessionEnd nor lazily create one.
                Provider->EndSession();
                Test->TestFalse(TEXT("EndSession while inactive leaves no session active"), Client->IsSessionActive());
                {
                    FScopeLock Lock(&Events->Mutex);
                    Test->TestEqual(TEXT("no SessionEnd emitted while inactive"), Events->Entries.Num(), 0);
                }

                Test->TestTrue(TEXT("StartSession succeeds"), Provider->StartSession());
                Test->TestTrue(TEXT("session active after StartSession"), Client->IsSessionActive());
                const FString ActiveSessionId = Provider->GetSessionID();
                Test->TestFalse(TEXT("session id created"), ActiveSessionId.IsEmpty());

                TArray<FAnalyticsEventAttribute> Defaults;
                Defaults.Emplace(TEXT("env"), TEXT("test"));
                Provider->SetDefaultEventAttributes(MoveTemp(Defaults));
                Test->TestEqual(TEXT("default attribute count"), Provider->GetDefaultEventAttributeCount(), 1);

                Provider->SetUserID(TEXT("analytics-user"));
                Test->TestEqual(TEXT("user id updated"), Provider->GetUserID(), FString(TEXT("analytics-user")));
                Provider->RecordEvent(TEXT("analytics_event"), {FAnalyticsEventAttribute(TEXT("k"), TEXT("v"))});
                Provider->EndSession();

                Test->TestFalse(TEXT("session inactive after EndSession"), Client->IsSessionActive());
                if (SessionMode == EPostHogSessionMode::Manual)
                {
                    Test->TestTrue(TEXT("manual session id empty after EndSession"), Provider->GetSessionID().IsEmpty());
                }
                {
                    FScopeLock Lock(&Events->Mutex);
                    bool bFoundSessionEnd = false;
                    for (const auto& Entry : Events->Entries)
                    {
                        if (Entry.Key == TEXT("SessionEnd") && Entry.Value == ActiveSessionId)
                        {
                            bFoundSessionEnd = true;
                            break;
                        }
                    }
                    Test->TestTrue(TEXT("SessionEnd captured with ended session id"), bFoundSessionEnd);
                }
            }

            Subsystem->UnbindAnalyticsProvider();
            Test->TestFalse(TEXT("unbound provider cleared"), FPostHogAnalyticsProvider::GetBoundProvider().IsValid());
            Subsystem->Shutdown();
            Phase = 2;
            return false;
        }
        if (Subsystem->GetState() == EPostHogSubsystemState::ShuttingDown) { return false; }
        Test->TestEqual(TEXT("idle after shutdown"), Subsystem->GetState(), EPostHogSubsystemState::Idle);
        return true;
    }

private:
    struct FCapturedEvents
    {
        FCriticalSection Mutex;
        TArray<TPair<FString, FString>> Entries;
    };

    FAutomationTestBase* Test;
    EPostHogSessionMode SessionMode;
    TSharedRef<FCapturedEvents, ESPMode::ThreadSafe> Events = MakeShared<FCapturedEvents, ESPMode::ThreadSafe>();
    TStrongObjectPtr<UGameInstance> Instance;
    FString Root;
    bool bPrevAuto = true;
    double Deadline = 0;
    int32 Phase = 0;
};
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FPostHogAnalyticsProviderTest, "PostHog.Analytics.Provider",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::ClientContext | EAutomationTestFlags::ProductFilter)

bool FPostHogAnalyticsProviderTest::RunTest(const FString&)
{
    ADD_LATENT_AUTOMATION_COMMAND(FAnalyticsLatent(this, EPostHogSessionMode::Manual));
    return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FPostHogAnalyticsProviderAutomaticTest, "PostHog.Analytics.ProviderAutomatic",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::ClientContext | EAutomationTestFlags::ProductFilter)

bool FPostHogAnalyticsProviderAutomaticTest::RunTest(const FString&)
{
    ADD_LATENT_AUTOMATION_COMMAND(FAnalyticsLatent(this, EPostHogSessionMode::Automatic));
    return true;
}
#endif
